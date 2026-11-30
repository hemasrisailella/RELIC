
from __future__ import annotations
import os, re, sys
from .types import ConversionResult

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


from .classify import classify as _classify_predicate

_NORM = {"complete": "complete", "partial": "partial", "impossible": "impossible",
         "no regexp_like found": "impossible"}
_CLASSIFY_TIMEOUT = 4.0      # seconds per pattern


class _BudgetExceeded(BaseException):
    """Raised by the budget's SIGALRM handler. A BaseException, not an Exception: the converter
    has `except Exception` clauses (exact_like, the prefilter walk, the split) that would
    otherwise swallow it wherever the alarm happened to land, so the budget fired or not by
    chance -- a 1,179-character cron regex ran 38 s under a 4 s budget. It is turned back into
    TimeoutError once out of the converter, which convert() reports as 'impossible'."""


def _classify(pattern, col, min_len, engine):
    """_classify_predicate under a wall-clock budget, as when the workload was built: a pattern
    whose classification does not finish in time is 'impossible'. SIGALRM only works on the
    main thread; off it we simply run without the budget."""
    import signal
    from . import translate as _rt
    token = _rt._ENGINE.set((engine or "postgres").lower())

    def _run():
        return _classify_predicate(pattern, col, min_len=min_len)

    try:
        try:
            def _h(sig, frm):
                raise _BudgetExceeded()
            prev = signal.signal(signal.SIGALRM, _h)
            signal.setitimer(signal.ITIMER_REAL, _CLASSIFY_TIMEOUT)
        except (ValueError, AttributeError):
            return _run()                      # not the main thread: no budget
        try:
            return _run()
        except _BudgetExceeded:
            raise TimeoutError("classify budget exceeded") from None
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, prev)
    finally:
        _rt._ENGINE.reset(token)
# An optional third argument is REGEXP_LIKE's flag string, letters c, i, s, m (SQL Server
# refuses any other, uppercase included, with error 19303). It is read as the equivalent
# leading inline group, merged with the pattern's own leading group.
_REGEXP = re.compile(r"regexp_like\s*\(\s*([A-Za-z_]\w*)\s*,\s*(N?)'((?:[^']|'')*)'\s*"
                     r"(?:,\s*'([A-Za-z]*)'\s*)?\)",
                     re.IGNORECASE | re.DOTALL)
_FROM = re.compile(r"\bfrom\s+([A-Za-z_][\w.]*)", re.IGNORECASE)
_SELECT = re.compile(r"\bselect\s+(.*?)\s+from\b", re.IGNORECASE | re.DOTALL)
# The only query shape Stage 1 rewrites: one table, and a WHERE clause that is exactly the
# REGEXP_LIKE call (\x00 marks where the call stood).
_SINGLE = re.compile(r"^\s*select\s+.+?\s+from\s+[A-Za-z_][\w.]*\s+where\s+\x00\s*$",
                     re.IGNORECASE | re.DOTALL)


# Casting a BLANK-PADDED column to text before matching.
#
# regexp_like(c, R) does not evaluate on `c`: its argument is coerced to text, and for
# character(n) that coercion STRIPS trailing blanks. LIKE does not -- PostgreSQL's native
# bpchar LIKE keeps them ("trailing spaces are significant in pattern matching"). So the
# two operators see DIFFERENT strings and the rewrite is not equivalent. Measured on
# tpcds customer.c_last_name, character(30):
#     regexp_like(c_last_name,'williams$')        -> 55 rows
#     c_last_name        LIKE '%williams'         ->  0 rows      (the emitted rewrite)
#     c_last_name::text  LIKE '%williams'         -> 55 rows
# It bites whenever the pattern is END-ANCHORED, and it bites the COMPLETE path, where the
# regex is dropped and nothing re-checks. It also fires in reverse: '%steingeing_%' matches
# a padding space that the trimmed regex subject does not have, returning extra rows.
#
# The fix is to translate the expression the regex actually receives, `c::text`, rather
# than the column. On text/varchar the cast is a no-op (varchar->text is binary-coercible,
# so the planner still matches an index), which is why it is applied ONLY to blank-padded
# columns: applying it everywhere would change the emitted SQL for every query in the
# corpus for no semantic gain.
_TEXT_CAST = {"postgres": "%s::text", "sqlserver": "CAST(%s AS NVARCHAR(MAX))"}


class Stage1Converter:
    def __init__(self, min_len: int = 1, engine: str = "postgres", blank_padded=None, supplementary=None,
                 supplementary_check=None):
        # `engine` selects the LIKE metacharacter set. T-SQL treats '[' as a class
        # delimiter, so a literal '[' must be escaped there or the emitted predicate
        # means something different -- measured: col LIKE '%x[bc]y%' matches 'x[bc]y'
        # on PostgreSQL but 'xby'/'xcy' on SQL Server. PostgreSQL output is unchanged.
        self.engine = (engine or "postgres").lower()
        # {(table, column)} whose type is character(n)/NCHAR(n); those get the text cast.
        # Empty/None means "nothing is blank-padded", i.e. the previous behaviour exactly.
        self.blank_padded = {(t.lower(), c.lower()) for t, c in (blank_padded or ())}
        # {(table, column)} that may hold characters outside the BMP (translate._COL_SUPPLEMENTARY):
        # there a single-character position that can match one has no exact LIKE image. Found
        # once per column (a LIKE over the high-surrogate range); empty means none does.
        self.supplementary = {(t.lower(), c.lower()) for t, c in (supplementary or ())}
        # or a callable (table, column) -> bool that finds out, e.g. Pipeline._holds_supplementary,
        # which asks the database once per column
        self.supplementary_check = supplementary_check
        # min_len: shortest literal admitted into a prefilter. 1 = no restriction.
        # A >=3 floor would match pg_trgm's trigram width (a shorter LIKE cannot use
        # the index), but it is an INDEX property, not a benefit judgement, and it does
        # not hold at all on a no-index column or on SQL Server (no trigram index, so a
        # substring LIKE always scans). Enforcing it here would veto at Stage 1 and the
        # benefit model would never see the query; weak prefilters are Stage 4's call,
        # and it already has the column's trigram frequencies and the LIKE term count.
        self.min_len = min_len
        # No `verify` knob: regex_translator has no per-query sampling check, by design.
        # Soundness is a property of the RULES and is certified once, offline
        # (paper S4.3), so the advisor carries no runtime semantic re-proof.

    def convert(self, query: str) -> ConversionResult:
        q = query.rstrip(";").strip()
        m, t = _REGEXP.search(q), _FROM.search(q)
        sm = _SELECT.search(q)
        table = t.group(1) if t else ""
        column = m.group(1) if m else ""
        pattern = m.group(3).replace("''", "'") if m else ""
        flags = (m.group(4) or "") if m else ""
        # A plain '...' pattern is converted to the database's code page before REGEXP_LIKE sees
        # it, so its non-ASCII characters may already be lost in the original query; the
        # rewrite cannot know which, so such a query is left unchanged. N'...' is exact.
        if m and not m.group(2) and (self.engine or "").lower() == "sqlserver" and not pattern.isascii():
            return ConversionResult(False, "impossible", q, None, t.group(1) if t else "", m.group(1), pattern,
                                    sm.group(1).strip() if sm else "*")
        if flags:
            # 's' and 'm' as their inline groups. Of 'i' and 'c' the LAST one wins, as the
            # engine reads them ('ic' is case-sensitive, 'ci' and 'ii' are not; measured by
            # experiments/setup/check_regex_syntax_acceptance.py). A leading inline group in the pattern applies
            # on top of the argument, so the two are merged. A letter the engine refuses makes
            # the original query fail, so the query is left as it is.
            from .translate import _lead_flags
            if set(flags) - set("ismc"):
                return ConversionResult(False, "impossible", q, None, table, column, pattern,
                                        sm.group(1).strip() if sm else "*")
            inl, body, prefix = _lead_flags(pattern)
            arg = set(flags) - {"i", "c"}
            if flags.rfind("i") > flags.rfind("c"):
                arg.add("i")
            merged = set(inl) | arg
            pattern = ("(?" + "".join(sorted(merged)) + ")" if merged else "") + body
        # the projection matters: an aggregate keeps a Gather that a row-returning
        # projection drops, so Stage 2 must probe and emit with the ORIGINAL select-list
        select = sm.group(1).strip() if sm else "*"
        if not m or not table:
            return ConversionResult(False, "impossible", q, None, table, column, pattern, select)
        # The rewrite is rebuilt below as "select <list> from <table> where <predicate>", so
        # anything else around the regex -- another conjunct, a NOT, a join, a GROUP BY --
        # would be silently dropped. Decline every other shape; the original query then runs.
        if not _SINGLE.match(q[:m.start()] + "\x00" + q[m.end():]):
            return ConversionResult(False, "impossible", q, None, table, column, pattern, select)
        col_expr = column
        if (table.lower(), column.lower()) in self.blank_padded:
            col_expr = _TEXT_CAST.get(self.engine, "%s::text") % column
        from . import translate as _rt
        supp = (table.lower(), column.lower()) in self.supplementary or \
            bool(self.supplementary_check and self.supplementary_check(table, column))
        stok = _rt.set_column_supplementary(supp)
        try:
            pred, status, _form = _classify(pattern, col_expr, self.min_len, self.engine)
        except Exception:
            return ConversionResult(False, "impossible", q, None, table, column, pattern, select)
        finally:
            _rt._COL_SUPPLEMENTARY.reset(stok)
        # rebuilt exactly as run_matrix_v2 did: "select * from <table> where <predicate>"
        translated = f"select {select} from {table} where {pred}"

        norm = _NORM.get(status, "impossible")
        if norm == "impossible" or not translated:
            return ConversionResult(False, "impossible", q, None, table, column, pattern, select)
        return ConversionResult(True, norm, q, translated.rstrip(";").strip(),
                                table, column, pattern, select)
