#!/usr/bin/env python3
import re
import sre_parse
from collections import namedtuple

_MAXREPEAT = sre_parse.MAXREPEAT

# A nested alternation clause: `branches` is a tuple of branch clause-lists (each a list of
# (clause, orderable) tuples). Rendered as an OR of each branch's own necessary-literal
# prefilter -- so x(ab.*cd|ef.*gh)y keeps BOTH literals of each branch, in order:
# %x% AND ((%ab%cd%) OR (%ef%gh%)) AND %y%.  Hashable (frozensets + tuples + bools).
Alt = namedtuple('Alt', ['branches'])


def _opname(t):
    return str(t).split('.')[-1]

# =====================================================================================
# locate regexp_like(col, 'pattern') in a SQL string
# =====================================================================================
def _regexp_like_re():
    # regexp_like ( <col> , <quote> <pattern> <quote> [ , <quote> <flags> <quote> ] )
    # The optional third argument is SQL Server's flag string ('s', 'i', 'm', ...). It is
    # captured because 's' decides whether '.' may become '_' -- see dot_is_exact.
    return re.compile(r"regexp_like\s*\(\s*([\w\.\"]+)\s*,\s*(['\"])(.*?)(?<!\\)\2\s*"
                      r"(?:,\s*(['\"])([A-Za-z]*)\4\s*)?\)",
                      re.IGNORECASE | re.DOTALL)

def _unescape(text, quote):
    # turn doubled quotes back into a single quote for the regex parser
    return text.replace(quote * 2, quote)

def _sql_quote(pattern):
    return pattern.replace("'", "''")


def _reg_lit(pattern):
    """The residual REGEXP_LIKE's pattern as a SQL literal. On SQL Server it is N'...': a plain
    literal is first converted to the database's code page, so a character outside it is
    lost (probe 33)."""
    return ("N'" if like_meta() is _LIKE_META["sqlserver"] else "'") + _sql_quote(pattern) + "'"

def _sql_str(body):
    """Wrap a LIKE body (where '\\' is the LIKE escape char) as a SQL string literal.

    A literal control character (e.g. a newline from '\\n' in the regex) cannot be written
    inline without the SQL spanning multiple lines, and the escape syntax is ENGINE-SPECIFIC:

      postgres   E'...' with the control encoded (\\n, \\t, ...).
      sqlserver  T-SQL has no E'...' prefix at all -- it parses the E as an identifier and
                 fails with "Incorrect syntax". The portable form is concatenation with
                 NCHAR(n), which SQL Server constant-folds, so the statement stays on one
                 line and the pattern is still a literal. Emitting the PostgreSQL form here
                 cost 80 rows (4 patterns x 10 datasets x 2 regimes) of the first
                 cross-engine sweep.
    """
    if all(ord(c) >= 0x20 for c in body):
        # N'...' on SQL Server: a plain literal is converted to the database's code page
        # first, which turns U+212A, U+017F, Greek and the like into '?' (probe 33)
        return ("N'" if like_meta() is _LIKE_META["sqlserver"] else "'") + body + "'"
    if like_meta() is _LIKE_META["sqlserver"]:
        parts, run = [], ""
        for ch in body:
            if ord(ch) >= 0x20:
                run += ch
            else:
                if run:
                    parts.append("N'" + run + "'"); run = ""
                parts.append("NCHAR(%d)" % ord(ch))
        if run:
            parts.append("N'" + run + "'")
        return " + ".join(parts) if parts else "N''"
    e = body.replace('\\', '\\\\')                        # protect LIKE-escape backslashes first
    for ch, esc in (('\n', '\\n'), ('\r', '\\r'), ('\t', '\\t'), ('\f', '\\f'), ('\v', '\\v')):
        e = e.replace(ch, esc)
    e = ''.join(c if ord(c) >= 0x20 else '\\x%02x' % ord(c) for c in e)   # any other controls
    return "E'" + e + "'"

# =====================================================================================
# 1. EXACT translation  (status = complete)  -- distribute into alternation-free paths
# =====================================================================================
# --- LIKE metacharacters are ENGINE-SPECIFIC -------------------------------------
# '%' and '_' are wildcards everywhere. T-SQL additionally reads '[' as the start of a
# character-class range, so a LIKE literal containing a bare '[' means something else
# there: col LIKE '%x[bc]y%' matches the literal 'x[bc]y' on PostgreSQL but 'xby'/'xcy'
# on SQL Server -- two false positives and a false negative (measured on both servers).
# A character class in the PATTERN is safe either way: it is enumerated into an OR of
# LIKEs and never passed through. A LITERAL '[' does survive into the LIKE body, so it
# must be escaped when the target is SQL Server.
#
# Selected per call via translate_query(..., engine=...). PostgreSQL is the default and
# its output is byte-identical to before this switch existed.
import contextvars as _contextvars

_LIKE_META = {"postgres": ("\\", "_", "%"), "sqlserver": ("\\", "_", "%", "[")}
_ENGINE = _contextvars.ContextVar("like_engine", default="postgres")

# Whether the engine's '.' matches a newline. This is NOT cosmetic: LIKE's '_' and '%'
# always match every character, newline included, so '.'->'_' and '.*'->'%' are exact only
# when the regex dialect agrees. PostgreSQL's POSIX ARE matches newline with '.' by
# default, so the equivalence holds. SQL Server's regex functions are built on RE2, whose
# '.' excludes '\n' unless the 's' flag is given -- there, '.*'->'%' ACCEPTS strings the
# regex rejects, i.e. the rewrite returns a superset. Measured on this workload: 574 of
# 19,922 SQL Server rewrites returned extra rows, every one of them on a pattern
# containing '.' and a column containing newlines.
_DOT_MATCHES_NEWLINE = {"postgres": True, "sqlserver": False}

# Whether the target column may contain a newline. When it cannot, '.' and '.*' are exact
# on any dialect, because the distinction never arises in the data. Default True is the
# conservative choice; the caller sets it False for a column verified newline-free.
_COL_NEWLINE = _contextvars.ContextVar("col_may_have_newline", default=True)

# Flags on the REGEXP_LIKE call being translated, e.g. 's' (dot matches newline, the RE2
# "s=true" mode), 'i', 'm'. Set per predicate by _translate_query. An 's' here restores
# '.' == '_' on ANY dialect, because the user has explicitly asked for the DOTALL reading.
_PATTERN_FLAGS = _contextvars.ContextVar("pattern_flags", default="")

# Set while building a deliberately INEXACT (superset) enumeration -- see superset_like.
_FORCE_DOT_EXACT = _contextvars.ContextVar("force_dot_exact", default=False)

# Whether the target column may hold characters outside the BMP. LIKE's '_' and every bracket
# consume ONE UTF-16 code unit under the binary collations RELIC requires (none of them is
# supplementary-character aware for NVARCHAR: LEN('a<U+1F600>b') is 4, 'a__b' matches it and
# 'a_b' does not), while RE2's '.' and classes consume one code point. On such a column a
# single-character position that can match a supplementary character -- a '.', a negated class,
# \D \W \S, a class with members above U+FFFF, a Unicode class \p/\P (whose table holds only
# its BMP members) -- has no exact LIKE image: it becomes one or two code units of anything
# (_supp_mark), the exact walk declines, and the prefilter walks read it as a width of one or
# two, which keeps them necessary. Measured by experiments/optimizer_probes/47-49. Default False:
# the caller declares the columns that hold such characters (Stage1Converter(supplementary=...)),
# as it declares newline-free ones.
_COL_SUPPLEMENTARY = _contextvars.ContextVar("col_may_have_supplementary", default=False)
# Set by exact_like around its parse: _note_supp() records there that the parse widened the
# pattern (a Unicode class read as any character, a position marked by _supp_mark), which
# makes the walk's result a superset, not an exact image.
_SUPP_HIT = _contextvars.ContextVar("supplementary_hit", default=None)


def _note_supp():
    h = _SUPP_HIT.get()
    if h is not None:
        h.append(1)

# Spellings callers actually pass. Without this, _DOT_MATCHES_NEWLINE.get('mssql', True)
# silently returns the PostgreSQL answer and the newline rule never fires.
_ENGINE_ALIAS = {"mssql": "sqlserver", "sql_server": "sqlserver", "sqlsrv": "sqlserver",
                 "postgresql": "postgres", "pg": "postgres"}


def dot_is_exact(engine=None):
    """True when '.'/'.*'/'.+' may be translated to '_'/'%' without losing exactness.

    Three ways it can hold:
      * the caller is building a superset on purpose (superset_like),
      * the pattern carries the 's' flag, so '.' matches newline by the user's own
        request and '_' is then its exact image,
      * the dialect's '.' already matches newline (PostgreSQL), or the column cannot
        contain one, so the distinction is unobservable.
    """
    if _FORCE_DOT_EXACT.get():
        return True
    if "s" in _PATTERN_FLAGS.get():
        return True
    eng = engine or _ENGINE.get()
    eng = _ENGINE_ALIAS.get(eng, eng)
    return _DOT_MATCHES_NEWLINE.get(eng, True) or not _COL_NEWLINE.get()


def set_pattern_flags(flags):
    """Declare the flag string of the REGEXP_LIKE call being translated."""
    return _PATTERN_FLAGS.set((flags or "").lower())


def set_column_supplementary(may_contain: bool):
    """Declare whether the target column may hold characters outside the BMP (see
    _COL_SUPPLEMENTARY). Returns the token so the caller can reset it."""
    return _COL_SUPPLEMENTARY.set(bool(may_contain))


def set_column_newline(may_contain: bool):
    """Declare whether the target column may contain a newline. Returns the token so the
    caller can reset it, mirroring set_engine."""
    return _COL_NEWLINE.set(bool(may_contain))


def like_meta(engine=None):
    return _LIKE_META.get(engine or _ENGINE.get(), _LIKE_META["postgres"])


def needs_escape_clause(text, engine=None):
    """True if the emitted literal used the backslash escape, so LIKE needs ESCAPE."""
    return any(c in text for c in like_meta(engine))


# Whether the engine's LIKE understands bracket character classes: '[abc]', '[a-z]' and
# the negated '[^a-z]'. T-SQL does (LIKE documents all four wildcards); PostgreSQL's LIKE
# has only '_' and '%', so there a class must still be multiplied out. Under a binary
# collation T-SQL's class and RE2's agree character for character, including that a
# NEGATED class matches a newline in both -- so unlike '.', a class needs no dot condition.
_LIKE_HAS_CLASSES = {"postgres": False, "sqlserver": True}

# Characters that cannot be written bare inside a LIKE bracket. ']' ends the class and
# '\\' introduces the ESCAPE character, so both are backslash-escaped, which makes the
# emitted predicate carry an ESCAPE clause. '%', '_' and '[' are ordinary literals inside
# a class and are emitted raw. '^' and '-' are positional and are placed, not escaped.
_CLASS_ESCAPE = "]\\"

# ---- Stage 1 ablation switches ------------------------------------------------------------
# With the learned layer removed, the positional prefilter and ordered fusion are the
# converter's principal algorithmic contributions and were never measured. These toggle
# each one off so the contribution can be priced. Both default to the shipped behaviour.
_POSITIONAL_PREFILTER = True   # False -> every literal is emitted as a bare %lit%
_ORDERED_FUSION = True         # False -> no run is fused; one LIKE per literal


# Translate an unflagged '.' as the negated class [^\n] instead of declining the pattern.
# Sound without inspecting the column: RE2's '.' excludes exactly the newline. Requires a
# dialect whose LIKE has bracket classes. Default off until the differential test certifies
# it; turning it on makes '.' EXACT rather than a superset, so patterns that were partial
# only because of a dot become complete.
_DOT_AS_CLASS = True



def like_has_classes(engine=None):
    """True when this dialect's LIKE supports bracket character classes."""
    eng = engine or _ENGINE.get()
    return _LIKE_HAS_CLASSES.get(_ENGINE_ALIAS.get(eng, eng), False)


def _class_member(ch):
    if ch == "'":
        return "''"                       # doubled for the enclosing SQL string literal
    return ("\\" + ch) if ch in _CLASS_ESCAPE else ch


def _like_class(items, negate):
    """Render a character class as a LIKE bracket expression, or None if it cannot be.

    `items` is a list of ('lit', ch) and ('range', lo, hi). '^' must not be the first
    member (there it would negate) and a literal '-' must be first or last (elsewhere it
    forms a range), so the members are ordered rather than escaped: '-' leads, '^' trails.
    """
    ranges, lits = [], []
    for it in items:
        if it[0] == "range":
            lo, hi = it[1], it[2]
            if lo in _CLASS_ESCAPE or hi in _CLASS_ESCAPE or lo in "^-" or hi in "^-":
                if ord(hi) - ord(lo) > 64:                  # unsafe endpoint, too wide to expand
                    return None
                lits += [chr(c) for c in range(ord(lo), ord(hi) + 1)]
            else:
                ranges.append((lo, hi))
        else:
            lits.append(it[1])
    if not ranges and not lits:
        return None
    dash = "-" in lits
    caret = "^" in lits
    plain = [c for c in lits if c not in "-^"]
    body = ("-" if dash else "") + "".join(f"{_class_member(a)}-{_class_member(b)}" for a, b in ranges) \
           + "".join(_class_member(c) for c in plain) + ("^" if caret else "")
    if not body:
        return None
    if body == "^" and not negate:
        return "^"                        # '[^]' would read as a negation; '^' is literal bare
    return "[" + ("^" if negate else "") + body + "]"


# RE2's Perl classes are ASCII and fixed (re2/syntax): \d = [0-9], \w = [0-9A-Za-z_],
# \s = [\t\n\f\r ] -- RE2 leaves out \v, which Python's \s includes. Python's sre_parse
# only names the category; its Unicode reading of it is never used, so each maps onto RE2's
# set and is one bracket expression like any other class.
_PERL = {"CATEGORY_DIGIT": [("range", "0", "9")],
         "CATEGORY_WORD": [("range", "0", "9"), ("range", "A", "Z"), ("range", "a", "z"), ("lit", "_")],
         "CATEGORY_SPACE": [("lit", c) for c in "\t\n\f\r "]}
_PERL_NOT = {"CATEGORY_NOT_DIGIT": "CATEGORY_DIGIT", "CATEGORY_NOT_WORD": "CATEGORY_WORD",
             "CATEGORY_NOT_SPACE": "CATEGORY_SPACE"}


def _class_items(arg):
    """sre_parse class members -> ('lit', ch) / ('range', lo, hi), or None if unsupported.

    A positive Perl class (\\d, \\w, \\s) contributes RE2's ASCII set. A negated one
    (\\D, \\W, \\S) inside a larger class is a union with a complement, which one bracket
    cannot say, so it is declined here; _class_spec handles one standing alone."""
    out = []
    for t in arg:
        k = _opname(t[0])
        if k == "LITERAL":
            out.append(("lit", chr(t[1])))
        elif k == "RANGE":
            out.append(("range", chr(t[1][0]), chr(t[1][1])))
        elif k == "NEGATE":
            continue
        elif k == "CATEGORY" and _opname(t[1]) in _PERL:
            out += _PERL[_opname(t[1])]
        else:
            return None
    return out


def _class_iv(arg):
    """Code-point intervals an IN node matches, complements included, or None."""
    neg = any(_opname(t[0]) == "NEGATE" for t in arg)
    iv = []
    for t in arg:
        k = _opname(t[0])
        if k == "NEGATE":
            continue
        if k == "LITERAL":
            iv.append((t[1], t[1]))
        elif k == "RANGE":
            iv.append((t[1][0], t[1][1]))
        elif k == "CATEGORY" and _opname(t[1]) in _PERL:
            iv += [(ord(it[1]), ord(it[2])) if it[0] == "range" else (ord(it[1]), ord(it[1]))
                   for it in _PERL[_opname(t[1])]]
        elif k == "CATEGORY" and _opname(t[1]) in _PERL_NOT:
            pos = [(ord(it[1]), ord(it[2])) if it[0] == "range" else (ord(it[1]), ord(it[1]))
                   for it in _PERL[_PERL_NOT[_opname(t[1])]]]
            iv += _iv_comp(pos)
        else:
            return None
    iv = _iv_norm(iv)
    return _iv_comp(iv) if neg else iv


def _iv_items(iv):
    """Intervals as class items, clipped to the BMP. Sound only on a column without
    supplementary characters; on one with them every such class is a _supp_mark first."""
    out = []
    for lo, hi in iv:
        if lo > 0xFFFF:
            continue
        hi = min(hi, 0xFFFF)
        out.append(("lit", chr(lo)) if lo == hi else ("range", chr(lo), chr(hi)))
    return out


def _class_spec(arg):
    """(items, negate) for an IN node, or None. A lone \\D, \\W or \\S is the negated
    bracket of its positive set. A class mixing members with a complement ([\\Da],
    [[:^alpha:]0-9]) is a union with a complement, which is still one bracket: its
    intervals are computed and written whichever way, positive or negated, is shorter. The
    same holds for a class that reaches the top of the BMP. Every other class keeps its
    members as written."""
    neg = any(_opname(t[0]) == "NEGATE" for t in arg)
    body = [t for t in arg if _opname(t[0]) != "NEGATE"]
    if len(body) == 1 and _opname(body[0][0]) == "CATEGORY" and _opname(body[0][1]) in _PERL_NOT:
        return list(_PERL[_PERL_NOT[_opname(body[0][1])]]), not neg     # [^\\D] is \\d
    nots = any(_opname(t[0]) == "CATEGORY" and _opname(t[1]) in _PERL_NOT for t in body)
    wide = any(_opname(t[0]) == "RANGE" and t[1][1] >= 0xFFFF or
               _opname(t[0]) == "LITERAL" and t[1] > 0xFFFF for t in body)
    if nots or wide:
        iv = _class_iv(arg)
        if iv is None or not _iv_items(iv):
            return None                                # empty, or supplementary characters only
        comp = _iv_comp(iv)
        if not _iv_items(comp):
            return None                                # every character: see _class_is_all
        top = _iv_and(iv, [(0, 0xFFFF)])             # the set within the BMP
        if len(_iv_items(comp)) < len(_iv_items(iv)) or top[-1][1] >= 0xFFFF:
            return _iv_items(comp), True
        return _iv_items(iv), False
    items = _class_items(body)
    return None if items is None else (items, neg)


def _covers_bmp(iv):
    return iv is not None and _iv_and(iv, [(0, 0xFFFF)]) == [(0, 0xFFFF)]


def _class_is_all(arg):
    return _covers_bmp(_class_iv(arg))


# (?i). RE2 matches case-insensitively by Unicode SIMPLE case folding: a letter matches every
# member of its fold orbit. For ASCII letters the orbit is the two cases, except that 'k' also
# matches U+212A KELVIN SIGN and 's' also matches U+017F LONG S. Under a binary collation LIKE
# compares code points, so each letter becomes the bracket of its orbit and a class becomes
# the bracket of its members' orbits (negated after folding, as RE2 negates). Only a leading,
# global (?i) is accepted, and only on an ASCII pattern: non-ASCII letters have orbits this
# table does not carry, so such patterns are declined.
_FOLD_EXTRA = {"k": "\u212a", "s": "\u017f"}


class _Unfoldable(Exception):
    pass


# Beyond ASCII, a letter's orbit comes from Unicode SIMPLE case folding, which RE2 uses:
# characters share an orbit when they fold to the same single character (casefold() when it
# yields one character, lower() otherwise). This keeps the dotless i apart from I/i and the
# dotted I alone, as simple folding does. Python's Unicode version may differ from the
# engine's, so a non-ASCII character is folded only if SQL Server confirmed its orbit
# (fold_verified.json, written by experiments/setup/check_case_folding.py); any other is declined.
def _simple_fold(c):
    f = c.casefold()
    if len(f) == 1:
        return f
    lo = c.lower()
    return lo if len(lo) == 1 else c


def _build_orbits():
    groups = {}
    for cp in range(0x10000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        c = chr(cp)
        groups.setdefault(_simple_fold(c), set()).add(c)
    orb = {}
    for g in groups.values():
        if len(g) > 1:
            o = "".join(sorted(g))
            for c in g:
                orb[c] = o
    return orb


_UNI_ORBIT = _build_orbits()
try:
    import json as _json, os as _os
    _FOLD_VERIFIED = frozenset(_json.load(open(_os.path.join(_os.path.dirname(
        _os.path.abspath(__file__)), "fold_verified.json")))["verified"])
except Exception:
    _FOLD_VERIFIED = frozenset()


def _orbit(c):
    if c.isascii() and c.isalpha():
        lo = c.lower()
        return lo + lo.upper() + _FOLD_EXTRA.get(lo, "")
    if c.isascii():
        return c
    if c not in _FOLD_VERIFIED:
        raise _Unfoldable()
    return _UNI_ORBIT.get(c, c)


def _fold_items(items):
    cps = set()
    for it in items:
        lo, hi = (ord(it[1]), ord(it[2])) if it[0] == "range" else (ord(it[1]), ord(it[1]))
        if hi > 0x7f and hi - lo > 4096:
            raise _Unfoldable()                    # a wide non-ASCII range: not folded
        cps.update(range(lo, hi + 1))
    for c in list(cps):
        cps.update(ord(x) for x in _orbit(chr(c)))
    out, cs, i = [], sorted(cps), 0
    while i < len(cs):
        j = i
        while j + 1 < len(cs) and cs[j + 1] == cs[j] + 1:
            j += 1
        if j - i >= 2:
            out.append(("range", chr(cs[i]), chr(cs[j])))
        else:
            out += [("lit", chr(c)) for c in cs[i:j + 1]]
        i = j + 1
    return out


def _class_tokens(items, neg):
    toks = [(sre_parse.NEGATE, None)] if neg else []
    for it in items:
        if it[0] == "range":
            toks.append((sre_parse.RANGE, (ord(it[1]), ord(it[2]))))
        else:
            toks.append((sre_parse.LITERAL, ord(it[1])))
    return toks


_ML_BEGIN, _ML_END = "AT_ML_BEGIN", "AT_ML_END"   # '^'/'$' under (?m): line anchors

# Relaxed reading, for the prefilter walk only. A piece the exact form cannot read -- a letter
# or class whose folding is not confirmed or too wide, a class with no member in the BMP, a
# line anchor beside a repetition -- is replaced by something that accepts MORE: any single
# character, or (for the anchor) nothing at all. Every match of the pattern is then a match
# of the relaxed one, so a prefilter necessary for the relaxed pattern is necessary for the
# original; the exact form never reads this way.
_RELAXED = _contextvars.ContextVar("relic_relaxed", default=False)
_ANY_CHAR = (sre_parse.ANY, "ALL")


def _normalize_char(op, arg, fold):
    """One single-character item, folded if `fold`: a letter becomes the class of its orbit,
    a class the class of its members' orbits (negated after folding, as RE2 negates)."""
    k = _opname(op)
    if k == "LITERAL":
        if not fold:
            return (op, arg)
        o = _orbit(chr(arg))
        return (op, arg) if len(o) == 1 else (sre_parse.IN, [(sre_parse.LITERAL, ord(x)) for x in o])
    if k == "NOT_LITERAL":
        members = _orbit(chr(arg)) if fold else chr(arg)
        return (sre_parse.IN, [(sre_parse.NEGATE, None)] + [(sre_parse.LITERAL, ord(x)) for x in members])
    spec = _class_spec(arg)
    if spec is None:
        raise _Unfoldable()
    return (op, _class_tokens(_fold_items(spec[0]), spec[1])) if fold else (op, arg)


def _normalize(toks, fold, dotall=False, multi=False):
    """Rewrite the parse tree into the fragment's own terms before any walk sees it.
    A one-character negated class [^a] is parsed as NOT_LITERAL; it is the class [^a] and
    becomes an IN node, so both walks treat it as the bracket it is. Flags apply per subtree,
    as RE2 applies them: under (?i) every letter and class is replaced by its fold-closed
    class; under (?s) a '.' is marked as matching every character; under (?m) '^' and '$' are
    marked as line anchors (resolved by _multiline). A scoped group (?i:...), (?-s:...)
    changes the state for its own subtree only."""
    out = []
    for op, arg in toks:
        k = _opname(op)
        if k == "ANY" and dotall:
            out.append((op, "ALL")); continue
        if k == "IN" and _class_is_all(arg):
            out.append((sre_parse.ANY, "ALL")); continue      # [\\s\\S], [\\d\\D], ...
        if k == "AT" and multi and _opname(arg) in ("AT_BEGINNING", "AT_END"):
            out.append((op, _ML_BEGIN if _opname(arg) == "AT_BEGINNING" else _ML_END)); continue
        if k in ("LITERAL", "NOT_LITERAL", "IN") and _RELAXED.get():
            try:
                out.append(_normalize_char(op, arg, fold))
            except _Unfoldable:
                out.append(_ANY_CHAR)                       # relaxed: any single character
            continue
        if k in ("LITERAL", "NOT_LITERAL") or (k == "IN" and fold):
            out.append(_normalize_char(op, arg, fold))
        elif k == "SUBPATTERN":
            add, dele = (arg[1] or 0), (arg[2] or 0)
            f2 = (fold or bool(add & sre_parse.SRE_FLAG_IGNORECASE)) and not (dele & sre_parse.SRE_FLAG_IGNORECASE)
            d2 = (dotall or bool(add & sre_parse.SRE_FLAG_DOTALL)) and not (dele & sre_parse.SRE_FLAG_DOTALL)
            m2 = (multi or bool(add & sre_parse.SRE_FLAG_MULTILINE)) and not (dele & sre_parse.SRE_FLAG_MULTILINE)
            body = _normalize(list(arg[-1]), f2, d2, m2)
            if body == [(sre_parse.ANY, "ALL")]:
                out.append(body[0])                          # (.|\\n) as a group: no backreferences in RE2
            else:
                out.append((op, (arg[0], 0, 0, body)))
        elif k in ("MAX_REPEAT", "MIN_REPEAT"):
            out.append((op, (arg[0], arg[1], _normalize(list(arg[2]), fold, dotall, multi))))
        elif k == "BRANCH":
            alts = [_normalize(list(b), fold, dotall, multi) for b in arg[1]]
            sets = [_char_set(b[0]) if len(b) == 1 else None for b in alts]
            if all(x is not None for x in sets) and _covers_bmp([i for x in sets for i in x]):
                out.append((sre_parse.ANY, "ALL"))           # (.|\\n): every character
            else:
                out.append((op, (arg[0], alts)))
        elif k in ("ASSERT", "ASSERT_NOT"):
            out.append((op, (arg[0], _normalize(list(arg[1]), fold, dotall, multi))))
        else:
            out.append((op, arg))
    return out



# One code point on a column that may hold supplementary characters: one or two UTF-16 code
# units of anything. _supp_mark replaces every single-character position that can match a
# supplementary character with it, the pattern's own dots too, except a '.' repeated without
# an upper bound and with a lower bound of 0 or 1 ('.*' is '%', '.+' is '_%': at least zero or
# one unit is at least zero or one character). Each replacement is recorded (_note_supp).
_SUPP_MARK = (sre_parse.MAX_REPEAT, (1, 2, [(sre_parse.ANY, "ALL")]))


def _bmp_positive(arg):
    """True when the IN node matches only BMP code points (so one code unit, whatever the
    collation): a positive class without members above U+FFFF or in the surrogate block."""
    try:
        iv = _class_iv(arg)
    except Exception:
        return False
    return bool(iv) and all(hi <= 0xFFFF for _, hi in iv) and not _iv_and(iv, [(0xD800, 0xDFFF)])


def _supp_mark(toks):
    """The normalised tree with every single-character position that can match a supplementary
    character replaced by _SUPP_MARK: a '.', a NOT_LITERAL, a class that is not BMP-positive.
    Literals and BMP-positive classes keep their one-code-unit image."""
    out = []
    for op, arg in toks:
        k = _opname(op)
        if k in ("MAX_REPEAT", "MIN_REPEAT") and arg[1] == sre_parse.MAXREPEAT and arg[0] <= 1 and \
                len(arg[2]) == 1 and _opname(arg[2][0][0]) == "ANY":
            out.append((op, arg))         # '.*' and '.+': at least 0 (1) units is at least 0 (1) characters
        elif k in ("ANY", "NOT_LITERAL") or (k == "IN" and not _bmp_positive(arg)):
            _note_supp()
            out.append(_SUPP_MARK)
        elif k == "SUBPATTERN":
            out.append((op, tuple(arg[:-1]) + (_supp_mark(list(arg[-1])),)))
        elif k in ("MAX_REPEAT", "MIN_REPEAT"):
            out.append((op, (arg[0], arg[1], _supp_mark(list(arg[2])))))
        elif k == "BRANCH":
            out.append((op, (arg[0], [_supp_mark(list(b)) for b in arg[1]])))
        elif k in ("ASSERT", "ASSERT_NOT"):
            out.append((op, (arg[0], _supp_mark(list(arg[1])))))
        else:
            out.append((op, arg))
    return out

def _like_tokens(body):
    """Walk a LIKE body yielding (kind, text): 'esc', 'class', 'wild' ('%'/'_'), 'lit'."""
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            yield ("esc", body[i:i + 2]); i += 2
        elif ch == "[":
            j = i + 1
            if j < n and body[j] == "^":
                j += 1
            while j < n:
                if body[j] == "\\" and j + 1 < n:
                    j += 2; continue
                if body[j] == "]":
                    break
                j += 1
            if j < n:
                yield ("class", body[i:j + 1]); i = j + 1
            else:
                yield ("lit", ch); i += 1
        elif ch in "%_":
            yield ("wild", ch); i += 1
        else:
            yield ("lit", ch); i += 1

# A counted repeat {m,n} needs one alternative per count in m..n. Neither bound is a
# soundness condition; both only limit output size, which MAX_LIKE_BRANCHES already bounds
# for the whole rewrite. A repeat is therefore expanded whenever n <= 64 (one LIKE body never
# exceeds 64 copies), and a pattern whose expansion passes the branch cap falls back to the
# prefilter like any other.
_COUNTED_SPREAD = 1000
_COUNTED_MAX = 1000          # SQL Server rejects counts above 1,000; the branch cap bounds output
_LIKE_MAX = 4000             # T-SQL caps a LIKE pattern at 8,000 bytes, 4,000 NVARCHAR characters

def _like_lit(ch):
    """Escape one literal character for use inside a LIKE pattern."""
    if ch in like_meta():
        return '\\' + ch
    if ch == "'":
        return "''"
    return ch

def _is_any(sub):
    toks = list(sub)
    return len(toks) == 1 and _opname(toks[0][0]) == 'ANY'

# Cap on the number of LIKE branches a complete rewrite may emit. Beyond it the converter
# declines the exact path and falls back to prefilter+regex. The cap is REQUIRED, not a
# tuning knob: uncapped, pattern 7853 of the community corpus (an 831-character date regex
# whose nested alternations multiply out) ran for 4.6 hours without returning; capped, it
# classifies as partial in 7.6 s. It never binds on the measured workload, whose widest
# rewrite is far below it, so every reported rewrite is unchanged. set_branch_cap() overrides.
MAX_LIKE_BRANCHES = 10_000


class _TooWide(Exception):
    pass


def set_branch_cap(n):
    """Set the maximum number of LIKE branches a complete rewrite may emit."""
    global MAX_LIKE_BRANCHES
    MAX_LIKE_BRANCHES = int(n)


class _Decline(Exception):
    """An anchor sits where the walk cannot decide feasibility exactly; decline the path set."""


def _mandatory(like):
    """True if the LIKE body forces at least one character (anything but a '%')."""
    return any(not (k == 'wild' and t == '%') for k, t in _like_tokens(like))


def _join(p, s):
    """Concatenate path s after path p, honouring anchors that are not at the edge of the
    concatenation. RE2's '^' (no 'm' flag) matches only at offset 0 and '$' only at the end,
    so '^' after a mandatory character, or a mandatory character after '$', makes the path
    unmatchable: it is returned dead and later dropped, which is exact. A body that is not
    mandatory is made of '%' alone (reachable only in the s-flag/superset modes): it denotes
    every string, the empty one included, and the anchor admits only the empty one, so the
    body is dropped, which is exact too. Join therefore never declines."""
    dead = p.get('dead') or s.get('dead')
    if s['astart'] and p['like']:
        if _mandatory(p['like']):
            dead = True
        else:
            p = dict(p, like='')                     # '%'... before '^': it matches nothing
    if p['aend'] and s['like']:
        if _mandatory(s['like']):
            dead = True
        else:
            s = dict(s, like='')                     # '%'... after '$': likewise
    return {'like': p['like'] + s['like'], 'astart': p['astart'] or s['astart'],
            'aend': p['aend'] or s['aend'], 'dead': dead}


def _path_count(tokens, cap):
    """N(R): the number of paths _distribute builds for `tokens`, dead ones included,
    capped at cap+1 (N(.) = N(class) = N(anchor) = 1, N(R1R2) = N(R1)N(R2),
    N(R1|R2) = N(R1)+N(R2), N(R?) = N(R)+1, N(R{m,n}) = sum_{k=m..n} N(R)^k, and 1 for a
    repetition of the dot-all). Every list _distribute holds is at most this large."""
    n = 1
    for op, arg in tokens:
        k = _opname(op)
        if k == 'SUBPATTERN':
            c = _path_count(list(arg[-1]), cap)
        elif k == 'BRANCH':
            c = 0
            for b in arg[1]:
                c += _path_count(list(b), cap)
                if c > cap:
                    break
        elif k in ('MAX_REPEAT', 'MIN_REPEAT'):
            mn, mx, sub = arg
            if mx == _MAXREPEAT:
                c = 1                                # dot-all repetition, or declined anyway
            else:
                b, c, pw = _path_count(list(sub), cap), 0, 1
                for i in range(mx + 1):                  # pw = b^i, held at cap+1 once past it
                    if i >= mn:
                        c += pw
                        if c > cap:
                            break
                    pw = min(pw * b, cap + 1)
        else:
            c = 1
        n *= c
        if n > cap:
            return cap + 1
    return n


def _distribute(tokens):
    """Return (paths, ok). Each path = dict(like=str, astart=bool, aend=bool).
    ok=False if any node is not exactly LIKE-expressible or the path set exceeds the cap."""
    paths = [{'like': '', 'astart': False, 'aend': False}]

    def cross(subpaths):
        out = []
        for p in paths:
            for sp in subpaths:
                out.append(_join(p, sp))
                if len(out) > MAX_LIKE_BRANCHES:
                    raise _TooWide()
        return out

    def append(text):
        """Append a fixed LIKE fragment to every path, via _join so anchors are honoured."""
        return [_join(p, {'like': text, 'astart': False, 'aend': False}) for p in paths]

    for op, arg in tokens:
        k = _opname(op)
        if k == 'LITERAL':
            paths = append(_like_lit(chr(arg)))
        elif k == 'ANY':
            if dot_is_exact() or arg == "ALL":        # (?s) in scope: '.' is every character
                paths = append('_')
            elif _DOT_AS_CLASS and like_has_classes():
                # '.' without the 's' flag is exactly [^\n]: RE2's dot excludes ONLY the
                # newline (it still matches '\r'). A dialect with bracket classes can say
                # that directly, so the dot needs no assumption about the column's data.
                cls = _like_class([("lit", "\n")], True)
                if cls is None:
                    return [], False
                paths = append(cls)
            else:
                return [], False            # '.' excludes newline here; '_' does not
        elif k == 'AT':
            a = _opname(arg)
            if a in ('AT_BEGINNING', 'AT_BEGINNING_STRING'):
                paths = [_join(p, {'like': '', 'astart': True, 'aend': False}) for p in paths]
            elif a in ('AT_END', 'AT_END_STRING'):
                paths = [_join(p, {'like': '', 'astart': False, 'aend': True}) for p in paths]
            else:
                return [], False                       # \b, \B, ... -> not LIKE-able
        elif k == 'IN':
            neg = any(_opname(t[0]) == 'NEGATE' for t in arg)
            if like_has_classes():
                # One bracket, no multiplying out. Exact in both directions under a binary
                # collation, for a negated class too (both match a newline).
                spec = _class_spec(arg)
                cls = _like_class(*spec) if spec is not None else None
                if cls is None:
                    return [], False
                paths = append(cls)
            elif neg:
                return [], False                       # negated class -> not LIKE-able
            else:
                chars = []
                for t in arg:
                    if _opname(t[0]) == 'LITERAL':
                        chars.append(chr(t[1]))
                    elif _opname(t[0]) == 'RANGE':
                        chars += [chr(c) for c in range(t[1][0], t[1][1] + 1)]
                    else:
                        return [], False               # category (\d etc.) inside class -> decline
                if not chars:
                    return [], False
                paths = cross([{'like': _like_lit(c), 'astart': False, 'aend': False} for c in chars])
        elif k in ('MAX_REPEAT', 'MIN_REPEAT'):
            mn, mx, sub = arg
            all_dot = any(a == "ALL" for _, a in list(sub))
            if mx == _MAXREPEAT and _is_any(sub):                     # .*, .+, .{m,}
                if not (dot_is_exact() or all_dot):
                    return [], False        # '.' excludes newline here; '%' and '_' do not
                paths = append('_' * mn + '%')
            elif mn == 0 and mx == 1:                                # x?
                sp, ok = _distribute(list(sub))
                if not ok:
                    return [], False
                paths = paths + cross(sp)               # with and without
            elif mx != _MAXREPEAT and mx - mn <= _COUNTED_SPREAD and mx <= _COUNTED_MAX:
                # A counted repeat is a concatenation: 'x{3}' is 'xxx'. Once a class costs
                # one LIKE element instead of |C| of them this no longer multiplies out,
                # so '[0-9]{4}' is simply '[0-9][0-9][0-9][0-9]'. A RANGE of counts still
                # needs one alternative per count, hence the spread cap.
                sp, ok = _distribute(list(sub))
                if not ok or (len(sp) != 1 and not like_has_classes()):
                    # Only a repeat whose body is a SINGLE path is lengthening rather than
                    # multiplying: '[0-9]{4}' is one path once a class is one bracket, but
                    # on a dialect without classes it is 10 paths and 10^4 alternatives,
                    # which is exactly the blow-up the old code declined. Keep declining it.
                    # With bracket classes a multi-path body ('(ab|cd){3}') is a product
                    # of its paths, bounded by the branch cap like any other.
                    return [], False
                union = []
                for cnt in range(mn, mx + 1):
                    reps = [{'like': '', 'astart': False, 'aend': False}]
                    for _ in range(cnt):
                        reps = [_join(r, s) for r in reps for s in sp]
                        if len(reps) > MAX_LIKE_BRANCHES:
                            raise _TooWide()
                    union += cross(reps)
                paths = union
            else:
                # Unbounded or very wide counted repeats are still declined: the prefilter
                # path handles them.
                return [], False
        elif k == 'SUBPATTERN':
            sp, ok = _distribute(list(arg[-1]))
            if not ok:
                return [], False
            paths = cross(sp)
        elif k == 'BRANCH':
            union = []
            for b in arg[1]:
                bp, ok = _distribute(list(b))
                if not ok:
                    return [], False
                union += cross(bp)
            paths = union
        else:
            return [], False
    # A (sub)pattern with no live path matches nothing: it contributes no path, so an
    # alternative that cannot match simply drops out of its alternation. Only an empty path
    # set for the WHOLE pattern (Lambda(R) empty) makes exact_like decline rather than emit FALSE.
    return [p for p in paths if not p.get('dead')], True

def _simplify_like(body):
    """Collapse redundant wildcards in a LIKE body. A maximal run of unescaped '%'/'_' keeps
    its exact count of '_' (each is one mandatory char) but at most ONE '%' (extra '%' add
    nothing), so '%_%'->'%_', '%%'->'%', 'foo%_%bar'->'foo_%bar'. Start-anchoring is preserved:
    a leading '%' is kept iff the pattern already began with '%' (a leading '_' would wrongly
    force the match to string position 0). Escaped literals (\\%, \\_) are left untouched."""
    # A bracket class is ONE token: the '%' and '_' inside it are literals, not wildcards.
    toks = [(k == 'wild', t) for k, t in _like_tokens(body)]
    out, j, n = [], 0, len(toks)
    while j < n:
        if not toks[j][0]:                               # literal token
            out.append(toks[j][1]); j += 1; continue
        e, k, has = j, 0, False                          # a maximal wildcard run [j, e)
        starts_pct = toks[j][1] == '%'
        while e < n and toks[e][0]:
            if toks[e][1] == '%':
                has = True
            else:
                k += 1
            e += 1
        if j == 0 and starts_pct:                        # keep the '%' at the front (unanchored)
            out.append('%' + '_' * k)
        elif has:                                        # one '%' suffices; put it after the '_'s
            out.append('_' * k + '%')
        else:
            out.append('_' * k)
        j = e
    return ''.join(out)

# NB the flag letters must be NON-EMPTY: "(?:" is an ordinary non-capturing group, not a
# flag, and declining it would reject most of the library (the running example included).
_INLINE_FLAG = re.compile(r"\(\?(?:[aiLmsux]+(?:-[aiLmsux]+)?|-[aiLmsux]+)[):]")


def has_inline_flag(pattern):
    """True when the pattern carries an inline flag group such as (?i) or (?s:...).

    Python's sre_parse applies these as GLOBAL parser state and emits no token for them,
    so a tree walk never sees them and they are silently dropped. That is unsound rather
    than merely imprecise: '(?i)error' would translate to LIKE '%error%', which under a
    case-sensitive collation rejects 'ERROR' -- a row the regex accepts. The same holds for
    (?s) and '.', and for (?m) and the anchors. We therefore decline such patterns rather
    than translate them. Measured over the 1,000-pattern library: 0 patterns are affected,
    so this closes a latent hole without changing any reported result.
    """
    return bool(pattern) and bool(_INLINE_FLAG.search(pattern))


# POSIX bracket classes. RE2, and so REGEXP_LIKE, reads [[:alpha:]] as one ASCII letter.
# Python's sre_parse does not know the syntax: it reads the class {[ : a l p h} followed
# by a literal ']', and the walk emitted LIKE '[[:alph]]' -- which accepts 'a]' and
# rejects 'A', so both the exact rewrite and any prefilter built from it were unsound.
# Each positive [:name:] inside a bracket expression is replaced by its RE2 ASCII range
# before parsing. A negated [:^name:] cannot in general be unioned into a bracket
# expression, so such patterns are declined. The REGEXP_LIKE residual keeps the original
# text. Measured over the 1,000-pattern library: 0 patterns are affected.
_POSIX_RANGES = {
    "alnum": "0-9A-Za-z", "alpha": "A-Za-z", "ascii": "\\x00-\\x7f", "blank": "\\t ",
    "cntrl": "\\x00-\\x1f\\x7f", "digit": "0-9", "graph": "!-~", "lower": "a-z",
    "print": " -~", "punct": "!-/:-@\\[-`{-~", "space": "\\t\\n\\v\\f\\r ",
    "upper": "A-Z", "word": "0-9A-Za-z_", "xdigit": "0-9A-Fa-f",
}
_POSIX_TOKEN = re.compile(r"\[:(\^?)([A-Za-z]+):\]")


_POSIX_IV = {
    "alnum": [(48, 57), (65, 90), (97, 122)], "alpha": [(65, 90), (97, 122)], "ascii": [(0, 127)],
    "blank": [(9, 9), (32, 32)], "cntrl": [(0, 31), (127, 127)], "digit": [(48, 57)],
    "graph": [(33, 126)], "lower": [(97, 122)], "print": [(32, 126)],
    "punct": [(33, 47), (58, 64), (91, 96), (123, 126)], "space": [(9, 13), (32, 32)],
    "upper": [(65, 90)], "word": [(48, 57), (65, 90), (95, 95), (97, 122)],
    "xdigit": [(48, 57), (65, 70), (97, 102)],
}


def _iv_text(iv):
    """Intervals as Python class text, every endpoint a \\u escape (BMP only)."""
    return "".join(("\\u%04x" % lo) if lo == hi else ("\\u%04x-\\u%04x" % (lo, hi))
                   for lo, hi in iv if lo <= 0xFFFF for hi in [min(hi, 0xFFFF)])


def _posix_expand(pattern):
    """`pattern` with every POSIX class inside a bracket expression replaced by its ASCII
    range, and a negated one by its complement within the BMP; None for an unknown name."""
    if not pattern or "[:" not in pattern:
        return pattern
    out, i, n, in_cls = [], 0, len(pattern), False
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            out.append(pattern[i:i + 2]); i += 2; continue
        if not in_cls:
            if ch == "[":
                in_cls = True; out.append(ch); i += 1
                if i < n and pattern[i] == "^":
                    out.append("^"); i += 1
                if i < n and pattern[i] == "]":          # leading ']' is a member
                    out.append("\\]"); i += 1
                continue
            out.append(ch); i += 1; continue
        m = _POSIX_TOKEN.match(pattern, i)
        if m:
            neg, name = m.group(1), m.group(2).lower()
            if name not in _POSIX_RANGES:
                return None
            out.append(_iv_text(_iv_comp(_POSIX_IV[name])) if neg else _POSIX_RANGES[name])
            i = m.end(); continue
        if ch == "]":
            in_cls = False
        out.append(ch); i += 1
    return "".join(out)


_FOLD_FLAG = "(?i)"
_FOLD_OK = True          # False -> (?i) patterns are declined, as before
_DOTALL_OK = True        # False -> (?s) patterns are declined, as before
_MULTILINE_OK = True     # False -> (?m) patterns are declined, as before
# One leading, global flag group of 'i', 's' and 'm' is read by the converter itself; any
# other flag ('U', a scoped (?i:...), a group later in the pattern) is declined.
_LEAD_FLAGS = re.compile(r"\(\?([imsU]+)\)")


def _lead_flags(pattern):
    """(flags, body, prefix): the leading global flag group of 'i'/'s' peeled off."""
    m = _LEAD_FLAGS.match(pattern or "")
    if not m or len(set(m.group(1))) != len(m.group(1)):
        return frozenset(), pattern, ""
    fl = frozenset(m.group(1)) - {"U"}             # U (ungreedy) never changes WHETHER a match exists
    if ("i" in fl and not _FOLD_OK) or ("s" in fl and not _DOTALL_OK) or ("m" in fl and not _MULTILINE_OK):
        return frozenset(), pattern, ""
    return fl, pattern[m.end():], ("(?" + "".join(sorted(fl)) + ")" if fl else "")


_FLAG_GROUP = re.compile(r"\(\?([imsU]*)(?:-([imsU]*))?(:|\))")


def _scan_groups(t):
    """Paren structure of a pattern text: {open index: close index}, the top-level '|' of
    each group (and of the whole text, under key -1), skipping escapes and classes."""
    close, bars, stack, i, incls = {}, {-1: []}, [], 0, False
    while i < len(t):
        c = t[i]
        if c == "\\":
            i += 2; continue
        if incls:
            if c == "]":
                incls = False
            i += 1; continue
        if c == "[":
            incls = True; i += 1
            if i < len(t) and t[i] == "^":
                i += 1
            if i < len(t) and t[i] == "]":
                i += 1
            continue
        if c == "(":
            stack.append(i); bars[i] = []
        elif c == ")":
            if not stack:
                return None
            close[stack.pop()] = i
        elif c == "|":
            bars[stack[-1] if stack else -1].append(i)
        i += 1
    return None if stack else (close, bars)


def _scope_flags(t):
    """Rewrite every flag group into a SCOPED one, as RE2 reads it, or return None when some
    flag is not one the converter reads. A non-scoped group in the middle, '(?i)', applies to
    the rest of its enclosing group -- across any later '|' of that group -- so
    'a(?i)b|c' becomes 'a(?i:b)|(?i:c)'. U is dropped: greediness never changes whether a
    match exists. Only i, s, m (and their negations) remain."""
    for _ in range(256):
        sg = _scan_groups(t)
        if sg is None:
            return None
        close, bars = sg
        hit = None
        for m in _FLAG_GROUP.finditer(t):
            st = m.start()
            if st > 0 and t[st - 1] == "\\":
                continue
            on, off, end = m.group(1), m.group(2) or "", m.group(3)
            if "U" in on + off or end == ")":
                hit = (m, on, off, end); break
        if hit is None:
            # anything left must be a scoped group of i/s/m; any other letter (Python's x, a,
            # L, u) would be applied silently by the parser, so decline
            for g in re.finditer(r"\(\?([a-zA-Z]*)(?:-([a-zA-Z]*))?([:)])", t):
                if g.start() > 0 and t[g.start() - 1] == "\\":
                    continue
                if set((g.group(1) or "") + (g.group(2) or "")) - set("ims"):
                    return None
            return t
        m, on, off, end = hit
        on, off = on.replace("U", ""), off.replace("U", "")
        if set(on) & set(off) or len(set(on)) != len(on) or len(set(off)) != len(off):
            return None
        spec = on + ("-" + off if off else "")
        if end == ":":                                  # scoped: only drop U
            t = t[:m.start()] + ("(?" + spec + ":" if spec else "(?:") + t[m.end():]
            continue
        # non-scoped at m.start(): find the enclosing group and its later top-level bars
        encl = [o for o in close if o < m.start() < close[o]]
        o = max(encl) if encl else -1
        gend = close[o] if o >= 0 else len(t)
        rest_bars = [b for b in bars[o] if b > m.end()]
        if not spec:
            t = t[:m.start()] + t[m.end():]; continue
        cuts = [m.end()] + [b + 1 for b in rest_bars]
        ends = rest_bars + [gend]
        pieces = [t[a:b] for a, b in zip(cuts, ends)]
        new = "|".join("(?" + spec + ":" + pc + ")" for pc in pieces)
        t = t[:m.start()] + new + t[gend:]
    return None


def _fold_split(pattern):
    """(fold, body): kept for callers that only ask about case folding."""
    fl, body, _ = _lead_flags(pattern)
    return ("i" in fl), body


# Unicode classes \\pN, \\p{Greek}, \\PN, \\P{Greek}: their BMP ranges, read from SQL Server
# itself (experiments/setup/build_unicode_classes.py asks REGEXP_LIKE about every BMP character), so they
# are the engine's own sets whatever Python's Unicode version. Without the table they are
# declined.
try:
    _UNI_CLASSES = {k: [tuple(x) for x in v] for k, v in _json.load(open(_os.path.join(
        _os.path.dirname(_os.path.abspath(__file__)), "unicode_classes.json"))).items()}
except Exception:
    _UNI_CLASSES = {}
_UNI_TOKEN = re.compile(r"\\([pP])(?:\{(\^?)([A-Za-z_]+)\}|([A-Za-z]))")
_POSIX_NAME = re.compile(r"\[:\^?[A-Za-z]+:\]")
_XBRACE = re.compile(r"\\x\{([0-9A-Fa-f]{1,6})\}")


def _re2_text(t):
    """RE2's spellings that Python's parser does not accept, rewritten into its own, or None
    when one cannot be: '\\z' (end of text) as '\\Z'; '\\x{HHHH}' as '\\uHHHH'; '\\Q...\\E' as
    escaped literals; a Unicode class as its ranges (inside a bracket, its members; outside,
    a bracket of them), a negated one as its complement within the BMP."""
    if t is None:
        return None
    out, i, n, incls = [], 0, len(t), False
    while i < n:
        c = t[i]
        if c == "\\" and i + 1 < n:
            d = t[i + 1]
            if d == "Q" and not incls:
                j = t.find("\\E", i + 2)
                lit = t[i + 2:] if j < 0 else t[i + 2:j]
                out.append("".join(re.escape(ch) for ch in lit))
                i = n if j < 0 else j + 2; continue
            if d == "z" and not incls:
                out.append("\\Z"); i += 2; continue
            m = _XBRACE.match(t, i)
            if m:
                cp = int(m.group(1), 16)
                if cp > 0xFFFF:
                    if not _RELAXED.get():
                        return None                  # outside the BMP: not in the columns' alphabet
                    out.append("\\U%08x" % cp if incls else "(?s:.)")   # relaxed: any character
                else:
                    out.append("\\u%04x" % cp)
                i = m.end(); continue
            m = _UNI_TOKEN.match(t, i)
            if m:
                name = m.group(3) or m.group(4)
                negate = (m.group(1) == "P") != bool(m.group(2))
                if _COL_SUPPLEMENTARY.get():
                    # the table holds only the class's BMP members: on a column with supplementary
                    # characters a lone class is any character (one or two code units, _supp_mark),
                    # and a class inside a bracket cannot be written at all
                    if incls:
                        return None
                    _note_supp()
                    out.append("(?s:.)"); i = m.end(); continue
                iv = [(0, 0xFFFF)] if name == "Any" else _UNI_CLASSES.get(name)
                if iv is None:
                    return None
                iv = _iv_comp(iv) if negate else iv
                iv = [(lo, min(hi, 0xFFFF)) for lo, hi in iv if lo <= 0xFFFF]
                if not iv:
                    if _RELAXED.get() and not incls:
                        out.append("(?s:.)"); i = m.end(); continue    # relaxed: any character
                    return None
                out.append(_iv_text(iv) if incls else "[" + _iv_text(iv) + "]")
                i = m.end()
                if incls and t.startswith("-", i) and not t.startswith("-]", i):
                    out.append("\\-"); i += 1             # RE2: a '-' after a class is literal
                continue
            out.append(t[i:i + 2]); i += 2
            if incls and d in "wWdDsS" and t.startswith("-", i) and not t.startswith("-]", i):
                out.append("\\-"); i += 1                 # '[\\w-.]': word characters, '-' and '.'
            continue
        if incls:
            m = _POSIX_NAME.match(t, i)
            if m:
                out.append(m.group(0)); i = m.end(); continue  # a POSIX name inside the class
            if c == "]":
                incls = False
        elif c == "[":
            incls = True; out.append(c); i += 1
            if i < n and t[i] == "^":
                out.append("^"); i += 1
            if i < n and t[i] == "]":
                out.append("\\]"); i += 1
            continue
        out.append(c); i += 1
    return "".join(out)


def _declined(pattern):
    """Patterns the tree walk cannot see correctly: a flag the converter does not read
    (anything but i, s, m, and the no-op U, leading, scoped or mid-pattern), an unknown
    POSIX or Unicode class, an RE2 spelling with no Python equivalent."""
    fl, body, _ = _lead_flags(pattern)
    b2 = _re2_text(_scope_flags(body))
    return b2 is None or _posix_expand(b2) is None


def _any_fold(pattern):
    """True if case folding applies anywhere in the pattern (leading, scoped or mid)."""
    return "i" in _lead_flags(pattern)[0] or bool(re.search(r"\(\?[msU]*i", pattern or ""))


class _DotAll:
    """While active, '.' matches every character: the pattern's own (?s) makes RE2's dot
    the full alphabet, so '_' and '%' are its exact images (see dot_is_exact)."""
    def __init__(self, pattern):
        self.on = "s" in _lead_flags(pattern)[0]
    def __enter__(self):
        self.tok = _PATTERN_FLAGS.set(_PATTERN_FLAGS.get() + "s") if self.on else None
    def __exit__(self, *a):
        if self.tok is not None:
            _PATTERN_FLAGS.reset(self.tok)


_TRIM_EDGES = True       # False -> repeats at unanchored edges are kept as written


def _trim_edge(toks, left):
    """REGEXP_LIKE searches: an unanchored pattern may match starting (ending) anywhere. So a
    repeat R{m,n} at a free edge matches iff R{m} does -- of k >= m contiguous copies, the m
    nearest the rest of the pattern are themselves a match -- and an optional element there
    can be dropped. Recurse through an unquantified group and every branch of an alternation
    at that edge; stop at any assertion (an anchor or \\b pins the edge)."""
    toks = list(toks)
    while toks:
        i = 0 if left else len(toks) - 1
        op, arg = toks[i]
        k = _opname(op)
        if k in ("MAX_REPEAT", "MIN_REPEAT"):
            mn, mx, sub = arg
            if mn == 0:
                del toks[i]; continue                  # zero copies suffice: drop, keep trimming
            if mx != mn:
                toks[i] = (op, (mn, mn, sub))
            break
        if k == "SUBPATTERN":
            toks[i] = (op, tuple(arg[:-1]) + (_trim_edge(list(arg[-1]), left),))
        elif k == "BRANCH":
            toks[i] = (op, (arg[0], [_trim_edge(list(b), left) for b in arg[1]]))
        break
    return toks


# Word boundaries. RE2's \\b holds where exactly one neighbour is an ASCII word character
# [0-9A-Za-z_], the ends of the value counting as non-word; \\B where neither or both are.
# It consumes nothing, so it is resolved into its neighbours before either walk runs:
#   * between two single-character items x\\by: keep the combinations of x's and y's word
#     and non-word parts in which exactly one side is a word character (both or neither for
#     \\B), as an alternation;
#   * at a free end of the pattern, the neighbour outside the match may be drawn in, since
#     REGEXP_LIKE searches: \\bfoo == (^|[^0-9A-Za-z_])foo, and \\b-x == [0-9A-Za-z_]-x;
#   * next to ^ or $, the end itself is the non-word neighbour: ^\\bX keeps X's word part.
# Any other neighbour (a repetition, a group) leaves the \\b in place, and the pattern takes
# the prefilter path as before. Word-ness is ASCII and unaffected by (?i): RE2 tests \\b on
# the characters themselves, so it is applied to the already folded classes.
_BOUNDARIES = True       # False -> \\b and \\B are left to the prefilter path, as before
_MAXCP = 0x10FFFF
_W_IV = [(48, 57), (65, 90), (95, 95), (97, 122)]


def _iv_norm(iv):
    out = []
    for lo, hi in sorted(iv):
        if out and lo <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def _iv_comp(iv):
    out, nxt = [], 0
    for lo, hi in _iv_norm(iv):
        if lo > nxt:
            out.append((nxt, lo - 1))
        nxt = hi + 1
    if nxt <= _MAXCP:
        out.append((nxt, _MAXCP))
    return out


def _iv_and(a, b):
    out = []
    for lo, hi in _iv_norm(a):
        for lo2, hi2 in _iv_norm(b):
            l, h = max(lo, lo2), min(hi, hi2)
            if l <= h:
                out.append((l, h))
    return _iv_norm(out)


def _char_set(tok):
    """Code-point intervals a single-character item matches, or None if it is not one."""
    op, arg = tok
    k = _opname(op)
    if k == "LITERAL":
        return [(arg, arg)]
    if k == "ANY":
        return [(0, _MAXCP)] if (arg == "ALL" or dot_is_exact()) else _iv_comp([(10, 10)])
    if k == "IN":
        spec = _class_spec(arg)
        if spec is None:
            return None
        iv = _iv_norm([(ord(it[1]), ord(it[2])) if it[0] == "range" else (ord(it[1]), ord(it[1]))
                       for it in spec[0]])
        return _iv_comp(iv) if spec[1] else iv
    return None


def _set_tok(iv):
    """An IN item matching exactly the intervals `iv` (negated when that is shorter), or None
    if empty or if it would need a supplementary-plane endpoint."""
    iv = _iv_norm(iv)
    if not iv:
        return None
    if len(iv) == 1 and iv[0][0] == iv[0][1]:
        return (sre_parse.LITERAL, iv[0][0])           # one character stays a literal
    comp = _iv_comp(iv)
    neg = len(comp) < len(iv)
    use = comp if neg else iv
    if any(h > 0xFFFF for _, h in use if h != _MAXCP) or (not neg and iv[-1][1] > 0xFFFF):
        return None
    use = [(l, min(h, 0xFFFF)) for l, h in use]
    toks = [(sre_parse.NEGATE, None)] if neg else []
    for l, h in use:
        toks.append((sre_parse.LITERAL, l) if l == h else (sre_parse.RANGE, (l, h)))
    return (sre_parse.IN, toks)


def _is_at(tok, *names):
    return tok is not None and _opname(tok[0]) == "AT" and _opname(tok[1]) in names


def _bound_alts(seqs):
    """Splice one alternative directly, wrap several in a BRANCH; None if any item is empty."""
    live = [s for s in seqs if all(t is not None for t in s)]
    if not live:
        return None
    return list(live[0]) if len(live) == 1 else [(sre_parse.BRANCH, (None, [list(s) for s in live]))]


def _resolve_boundaries(toks, lfree, rfree):
    toks = list(toks)
    n = len(toks)
    for j, (op, arg) in enumerate(toks):                 # edge groups first
        k = _opname(op)
        lf, rf = lfree and j == 0, rfree and j == n - 1
        if k == "SUBPATTERN":
            toks[j] = (op, tuple(arg[:-1]) + (_resolve_boundaries(list(arg[-1]), lf, rf),))
        elif k == "BRANCH":
            toks[j] = (op, (arg[0], [_resolve_boundaries(list(b), lf, rf) for b in arg[1]]))
    W, NW = _W_IV, _iv_comp(_W_IV)
    j = 0
    while j < len(toks):
        if not _is_at(toks[j], "AT_BOUNDARY", "AT_NON_BOUNDARY"):
            j += 1; continue
        nb = _opname(toks[j][1]) == "AT_NON_BOUNDARY"
        P = toks[j - 1] if j > 0 else None
        N = toks[j + 1] if j + 1 < len(toks) else None
        SP = _char_set(P) if P is not None else None
        SN = _char_set(N) if N is not None else None
        new, lo, hi = None, j, j + 1
        if SP is not None and SN is not None:            # x \b y
            pairs = ([(W, W), (NW, NW)] if nb else [(W, NW), (NW, W)])
            new = _bound_alts([[_set_tok(_iv_and(SP, a)), _set_tok(_iv_and(SN, b))] for a, b in pairs])
            lo, hi = j - 1, j + 2
        elif P is None and j == 0 and lfree and SN is not None:      # free start
            beg = (sre_parse.AT, sre_parse.AT_BEGINNING)
            if nb:
                seqs = [[beg, _set_tok(_iv_and(SN, NW))], [_set_tok(W), _set_tok(_iv_and(SN, W))],
                        [_set_tok(NW), _set_tok(_iv_and(SN, NW))]]
            else:
                seqs = [[beg, _set_tok(_iv_and(SN, W))], [_set_tok(NW), _set_tok(_iv_and(SN, W))],
                        [_set_tok(W), _set_tok(_iv_and(SN, NW))]]
            new = _bound_alts(seqs); lo, hi = j, j + 2
        elif _is_at(P, "AT_BEGINNING", "AT_BEGINNING_STRING") and SN is not None:   # ^\b
            new = _bound_alts([[_set_tok(_iv_and(SN, NW if nb else W))]]); lo, hi = j, j + 2
        elif N is None and j == len(toks) - 1 and rfree and SP is not None:          # free end
            end = (sre_parse.AT, sre_parse.AT_END)
            if nb:
                seqs = [[_set_tok(_iv_and(SP, NW)), end], [_set_tok(_iv_and(SP, W)), _set_tok(W)],
                        [_set_tok(_iv_and(SP, NW)), _set_tok(NW)]]
            else:
                seqs = [[_set_tok(_iv_and(SP, W)), end], [_set_tok(_iv_and(SP, W)), _set_tok(NW)],
                        [_set_tok(_iv_and(SP, NW)), _set_tok(W)]]
            new = _bound_alts(seqs); lo, hi = j - 1, j + 1
        elif _is_at(N, "AT_END", "AT_END_STRING") and SP is not None:              # \b$
            new = _bound_alts([[_set_tok(_iv_and(SP, NW if nb else W))]]); lo, hi = j - 1, j + 1
        if new is None:
            j += 1; continue
        toks[lo:hi] = new
        j = lo + len(new)
    return toks


class _NoMultiline(Exception):
    """A multi-line anchor whose neighbour is not a fixed character: decline."""


def _multiline(toks, lfree, rfree):
    """Under (?m), RE2's '^' matches at the start of the value or right after a newline, and
    '$' at the end or right before one ('\\A' and '\\z' keep their meaning). Rewrite each into
    text anchors and newline characters: at a free end of the pattern, the newline outside the
    match may be drawn into it, since REGEXP_LIKE searches ('^abc' == '(\\A|\\n)abc'); in the
    middle, the neighbour on the anchor's outer side must be the newline itself, so a single-
    character neighbour is narrowed to it. Any other neighbour raises _NoMultiline."""
    toks = list(toks)
    n = len(toks)
    for j, (op, arg) in enumerate(toks):
        k = _opname(op)
        lf, rf = lfree and j == 0, rfree and j == n - 1
        if k == "SUBPATTERN":
            toks[j] = (op, tuple(arg[:-1]) + (_multiline(list(arg[-1]), lf, rf),))
        elif k == "BRANCH":
            toks[j] = (op, (arg[0], [_multiline(list(b), lf, rf) for b in arg[1]]))
        elif k in ("MAX_REPEAT", "MIN_REPEAT"):
            toks[j] = (op, (arg[0], arg[1], _multiline(list(arg[2]), False, False)))
        elif k in ("ASSERT", "ASSERT_NOT"):
            toks[j] = (op, (arg[0], _multiline(list(arg[1]), False, False)))
    nl = (sre_parse.LITERAL, 10)
    out, j = [], 0
    while j < len(toks):
        t = toks[j]
        if _is_at(t, _ML_BEGIN):
            if j == 0 and lfree:
                out.append((sre_parse.BRANCH, (None, [[(sre_parse.AT, sre_parse.AT_BEGINNING_STRING)], [nl]])))
            elif out and _char_set(out[-1]) is not None:
                if not _iv_and(_char_set(out[-1]), [(10, 10)]):
                    raise _NoMultiline()                  # the line start can never hold
                out[-1] = nl
            elif not _RELAXED.get():
                raise _NoMultiline()                      # relaxed: the anchor is dropped
            j += 1; continue
        if _is_at(t, _ML_END):
            if j == len(toks) - 1 and rfree:
                out.append((sre_parse.BRANCH, (None, [[(sre_parse.AT, sre_parse.AT_END_STRING)], [nl]])))
                j += 1; continue
            if j + 1 < len(toks) and _char_set(toks[j + 1]) is not None:
                if not _iv_and(_char_set(toks[j + 1]), [(10, 10)]):
                    raise _NoMultiline()
                out.append(nl); j += 2; continue
            if not _RELAXED.get():
                raise _NoMultiline()
            j += 1; continue
        out.append(t); j += 1
    return out


def _parse(pattern):
    """The normalised parse tree the walks consume (see _normalize). Raises on a pattern
    the walks cannot represent; every caller treats that as a decline."""
    fl, body, _ = _lead_flags(pattern)
    body = _re2_text(_scope_flags(body))
    if body is None:
        raise _Unfoldable()
    toks = _normalize(list(sre_parse.parse(_posix_expand(body))), "i" in fl, "s" in fl, "m" in fl)
    ops = list(_walk_ops(toks))
    lines = any(_opname(o) == "AT" and a in (_ML_BEGIN, _ML_END) for o, a in ops)
    if any(_opname(o) == "GROUPREF" for o, _ in ops):
        if lines:
            raise _NoMultiline()
        return toks
    if _TRIM_EDGES:
        toks = _trim_edge(_trim_edge(toks, True), False)
    if lines:
        toks = _multiline(toks, True, True)
    if _BOUNDARIES:
        toks = _resolve_boundaries(toks, True, True)
    if _COL_SUPPLEMENTARY.get():
        toks = _supp_mark(toks)                      # last: what the trims left is what LIKE must match
    return toks


def _walk_ops(toks):
    for op, arg in toks:
        yield op, arg
        k = _opname(op)
        if k == "SUBPATTERN":
            yield from _walk_ops(list(arg[-1]))
        elif k in ("MAX_REPEAT", "MIN_REPEAT"):
            yield from _walk_ops(list(arg[2]))
        elif k == "BRANCH":
            for b in arg[1]:
                yield from _walk_ops(list(b))
        elif k in ("ASSERT", "ASSERT_NOT"):
            yield from _walk_ops(list(arg[1]))


def exact_like(pattern, col="COL"):
    """Exact LIKE predicate if `pattern` is fully LIKE-expressible, else None."""
    if _declined(pattern):
        return None
    try:
        hit, htok = [], _SUPP_HIT.set([])
        try:
            toks = _parse(pattern)
        finally:
            hit = _SUPP_HIT.get(); _SUPP_HIT.reset(htok)
        if _COL_SUPPLEMENTARY.get() and not _FORCE_DOT_EXACT.get() and hit:
            return None                                  # the parse widened the pattern: no exact image
        if _path_count(toks, MAX_LIKE_BRANCHES) > MAX_LIKE_BRANCHES:
            return None                                  # more paths than the cap: decided up front
        paths, ok = _distribute(toks)
    except Exception:
        return None
    if not ok or not paths:
        return None
    clauses = []
    seen = set()
    for p in paths:
        lk = p['like']
        if not p['astart'] and not lk.startswith('%'):
            lk = '%' + lk
        # NB no `and not lk.endswith('%')` guard. endswith is a CHARACTER test, and an
        # ESCAPED literal percent ends with '%': for the regex 100% the path body is
        # '100\\%', so the guard suppressed the closing wildcard and emitted
        #     c LIKE '%100\\%' ESCAPE '\\'      -- "ends with 100%"
        # instead of "contains 100%". regexp_like('100% off','100%') is true and that
        # rewrite is false; the status is `complete`, so the regex is dropped and the row
        # disappears. Live on pattern _0402 in the workload (10 instantiated queries).
        # `aend` alone is necessary AND sufficient -- the guard was redundant and wrong.
        if not p['aend']:
            lk = lk + '%'
        lk = _simplify_like(lk)                          # drop redundant wildcards (%_% -> %_)
        if len(lk) > _LIKE_MAX:
            return None                                  # T-SQL would reject the pattern
        esc = " ESCAPE '\\'" if '\\' in lk else ""
        clause = f"({col} LIKE {_sql_str(lk)}{esc})"
        if clause not in seen:
            seen.add(clause)
            clauses.append(clause)
    return " OR ".join(clauses)


def superset_like(pattern, col="COL"):
    """The LIKE enumeration built with '.'->'_' and '.*'->'%' even where that is NOT exact.

    When dot_is_exact() is false this predicate ACCEPTS strings the regex rejects, and
    never the reverse: '_' matches every character '.' does, plus newline, and '%' every
    string '.*' does, plus those containing one.  The result is therefore a sound
    NECESSARY condition for the pattern and may be conjoined with the residual
    REGEXP_LIKE as a prefilter (Stage 1 "superset-prefilter" form).

    Returns None when the pattern is not enumerable for some reason OTHER than the dot
    rule -- a back-reference, a negated class, \b, and so on.
    """
    tok = _FORCE_DOT_EXACT.set(True)
    try:
        return exact_like(pattern, col)
    finally:
        _FORCE_DOT_EXACT.reset(tok)

# =====================================================================================
# 2. NECESSARY-LITERAL PREFILTER  (status = partial)
# =====================================================================================
# Classes as positioned members of the necessary-literal walk. Without them a class only
# contributes its width (one '_'), so '\\(\\s*[1-9]\\d{2}\\s*\\)' yields '%(%)%'. With them a
# class is one more run element, and the run renders it as its bracket: '%(%[1-9][0-9][0-9]%)%'.
# Inside the walk a class is carried as ONE private-use character standing for its bracket,
# so every width, gap and substring computation of the literal walk applies unchanged (a
# class consumes exactly one character, as a literal does); _like_escape writes the bracket
# back out. Identical brackets share one sentinel, so substring subsumption in _dedup stays
# sound. Two rules keep the change a sharpening and nothing more:
#   * a run made only of wide classes ('%[a-z]%') is dropped unless it is anchored -- it
#     costs a LIKE and rejects almost nothing;
#   * a pattern whose class-blind walk finds no prefilter still gets none (necessary_prefilter),
#     so classes never turn a declined pattern into a partial one.
_PREFILTER_CLASSES = True            # False -> classes are widths only, as before
_CLASSES_DECIDE = True               # True -> a prefilter of anchored or narrow classes alone is kept
                                     #  (^[a-z]+[0-9]+$ -> '[a-z]%[0-9]'); False -> a prefilter exists
                                     #  only where the class-blind walk finds a literal, as before
_DROP_BARE_RESTART = True            # False -> keep a restarted repeat copy that gained nothing
_SENT_LO, _SENT_HI = 0xF0000, 0xFFFFD # Supplementary Private Use Area-A
_SENT_OF, _SENT_BR, _SENT_NARROW = {}, {}, {}
_CLASSES_OFF = _contextvars.ContextVar("prefilter_classes_off", default=False)


def _class_sentinel(arg):
    """The sentinel standing for the bracket of IN node `arg`, or None when classes are off,
    the dialect has no brackets, or the class has no bracket form."""
    if not _PREFILTER_CLASSES or _CLASSES_OFF.get() or not like_has_classes():
        return None
    spec = _class_spec(arg)
    br = _like_class(*spec) if spec is not None else None
    if br is None:
        return None
    s = _SENT_OF.get(br)
    if s is None:
        s = chr(_SENT_LO + len(_SENT_OF))
        _SENT_OF[br], _SENT_BR[s] = s, br
        size = sum(ord(it[2]) - ord(it[1]) + 1 if it[0] == "range" else 1 for it in spec[0])
        _SENT_NARROW[s] = (not spec[1]) and size <= 4
    return s


def _selective(text):
    """True if a run holds a literal character or a narrow class (at most four members)."""
    return any((c not in _SENT_BR) or _SENT_NARROW[c] for c in text)


def _lit_needs_escape(lit):
    plain = "".join(c for c in lit if c not in _SENT_BR)
    return needs_escape_clause(plain) or any("\\" in _SENT_BR[c] for c in lit if c in _SENT_BR)


def _literal_run(toks):
    """Return the literal string if `toks` is made only of literals (descending through
    groups), else None.  e.g.  b -> 'b',  (ab) -> 'ab',  [0-9] -> None (or its sentinel
    when classes are positioned run members)."""
    s = ""
    for op, arg in toks:
        k = _opname(op)
        if k == 'LITERAL':
            s += chr(arg)
        elif k == 'IN' and _class_sentinel(arg) is not None:
            s += _class_sentinel(arg)
        elif k == 'SUBPATTERN':
            inner = _literal_run(list(arg[-1]))
            if inner is None:
                return None
            s += inner
        else:
            return None
    return s

def _exact_width(toks):
    """Exact number of characters `toks` always consumes, or None if it varies.
    LIKE's '_' encodes a known width, so a gap of known width between two necessary
    literals can be emitted as that many underscores instead of a '%' -- which is both
    more selective and, unlike '%', incapable of letting the two literals overlap."""
    total = 0
    for op, arg in toks:
        k = _opname(op)
        if k == 'LITERAL':
            total += 1
        elif k in ('ANY', 'IN', 'NOT_LITERAL'):
            total += 1
        elif k in ('AT', 'ASSERT', 'ASSERT_NOT'):
            continue                                  # zero-width
        elif k in ('MAX_REPEAT', 'MIN_REPEAT'):
            mn, mx, sub = arg
            if mn != mx or mx is _MAXREPEAT:
                return None
            w = _exact_width(list(sub))
            if w is None:
                return None
            total += mn * w
        elif k == 'SUBPATTERN':
            w = _exact_width(list(arg[-1]))
            if w is None:
                return None
            total += w
        elif k == 'BRANCH':
            ws = [_exact_width(list(b)) for b in arg[1]]
            if not ws or any(w is None for w in ws) or len(set(ws)) != 1:
                return None
            total += ws[0]
        else:
            return None
    return total


def _min_width(toks):
    """Fewest characters `toks` can consume. A lower bound: any node it does not know counts
    as 0, which can only withhold a fusion, never license an unsound one."""
    total = 0
    for op, arg in toks:
        k = _opname(op)
        if k in ('LITERAL', 'ANY', 'IN', 'NOT_LITERAL'):
            total += 1
        elif k in ('MAX_REPEAT', 'MIN_REPEAT'):
            total += arg[0] * _min_width(list(arg[2]))
        elif k == 'SUBPATTERN':
            total += _min_width(list(arg[-1]))
        elif k == 'BRANCH':
            total += min((_min_width(list(b)) for b in arg[1]), default=0)
    return total


def _pattern_min_width(pattern):
    """Fewest characters any match of `pattern` has, read as the prefilter walk reads it."""
    tok = _RELAXED.set(True)
    try:
        return _min_width(_parse(pattern))
    except Exception:
        return 0
    finally:
        _RELAXED.reset(tok)


def _strip_outer_anchors(toks):
    """StripOuterAnchors (Algorithm 3, line 2): peel a leading ^ and a trailing $ off the
    token list and report them as the inherited (lambda, rho) flags. Anchors anywhere else
    stay in the list and fall through to the catch-all, which flushes and contributes no
    clause -- exactly what the printed algorithm does for an unhandled node."""
    toks = list(toks)
    lanch = ranch = False
    if toks and _opname(toks[0][0]) == 'AT' and 'AT_BEGINNING' in str(toks[0][1]):
        toks = toks[1:]; lanch = True
    if toks and _opname(toks[-1][0]) == 'AT' and 'AT_END' in str(toks[-1][1]):
        toks = toks[:-1]; ranch = True
    return toks, lanch, ranch


def _clauses(toks, lanch=False, ranch=False):
    """AND-list of (clause, orderable, anch) where clause = frozenset of literal alternatives
    (OR'd), orderable=False marks a clause that may OVERLAP the previous one (so it must NOT
    be concatenated after it in an ordered LIKE), and anch in {'', 'L', 'R', 'LR'} records
    which end of the value the literal is pinned to.  Sound by construction. Keeps literal
    runs contiguous across +/{k,} of a literal unit (ab+ -> 'ab', a{3} -> 'aaa').

    `lanch`/`ranch` are Algorithm 3's lambda/rho: lanch means every occurrence of this token
    list starts at position 0, ranch that it ends at the last position. A run inherits L only
    if it began at token 0 with nothing consumed before it, and R only if it is still open
    when the list ends -- which is what makes '^...@gmail\\.com$' emit '%@gmail.com' rather
    than '%@gmail.com%'."""
    toks, l0, r0 = _strip_outer_anchors(toks)
    lanch, ranch = lanch or l0, ranch or r0
    out, run, run_restart = [], "", False
    restart_lit = None                                   # the copy a variable repeat restarted with
    run_start = -1                                       # token index the current run opened at
    last = len(toks) - 1
    gap = 0                                              # exact width since the last clause,
                                                         #  or None once it becomes variable

    def open_run(i):
        nonlocal run_start
        if not run:
            run_start = i

    def bump(toks_or_width):
        # accumulate the width of material that does NOT join the run
        nonlocal gap
        if gap is None:
            return
        w = (toks_or_width if isinstance(toks_or_width, int)
             else _exact_width(toks_or_width))
        gap = None if w is None else gap + w

    def splice(child):
        """Merge a recursive result into `out`.

        A nested _clauses() call starts its own gap counter at 0, so its first clause would
        otherwise claim "zero characters since the previous clause" when what the 0 really
        measures is the start of the SUB-list. That is how `Quoting\\s*.{1,120}?:\\s*(\\n)+\\s*(>\\s*)`
        came out as '%Quoting%:>%', gluing ':' to '>' across a mandatory newline. Unless the
        child genuinely inherited the left anchor -- in which case its gap IS measured from
        position 0 -- the distance is unknown, and so is the distance from the child's last
        clause to whatever follows it."""
        nonlocal gap
        child = list(child)
        if child:
            lits, o, a, gb, ga = child[0]
            if "L" not in a:
                child[0] = (lits, o, a, None, ga)
            out.extend(child)
            gap = None
        return child

    def flush(tail=False):
        # Newline/CR/formfeed/tab break a run into ordered segments and never reach a LIKE
        # literal: a raw newline would split the emitted SQL across lines, and a
        # whitespace-only run has no useful selectivity (ubiquitous, non-indexable). So
        # '\n+' -> nothing, 'foo\nbar' -> '%foo_bar%'. Boundary whitespace on each segment is
        # stripped too -- but the stripped characters are still in the string, one character
        # each, so every distance is measured on the UNSTRIPPED run: the first segment's gap
        # includes its leading whitespace, each later segment sits an exact number of
        # characters after the previous one, and the gap carried past the run counts the
        # trailing whitespace. Measuring on the stripped text placed every following '_' too
        # early: '(file: )(.....)' came out as '%file:_____', a prefilter that rejects true
        # matches; and a trailing ' ' before '$' came out as a right-anchored '%foo'.
        # `tail` marks the post-loop flush, the only one whose last segment can inherit rho.
        nonlocal run, run_restart, run_start, restart_lit
        nonlocal gap
        # The restarted copy of a variable repeat (ab+ -> 'ab', then 'b') is kept so it can
        # fuse with what follows ('bc' in ab+c). Flushed with nothing appended it says only
        # "the unit occurs", which the previous clause already says; and whatever follows
        # starts after the repeat's LAST copy, so it cannot overlap the previous clause and
        # may be ordered after it. Drop it -- unless it would carry the right anchor
        # ('^ab+$' ends with 'b', which nothing else says).
        if (_DROP_BARE_RESTART and run_restart and run == restart_lit
                and not (tail and ranch)):
            run, run_restart, run_start, restart_lit = "", False, -1, None
            return
        restart_lit = None
        segs = []                                  # (start, end, text) within the unstripped run
        for m in re.finditer(r'[^\n\r\f\v\t]+', run):
            t = m.group()
            if t.strip():
                lead = len(t) - len(t.lstrip())
                segs.append((m.start() + lead, m.start() + lead + len(t.strip()), t.strip()))
        for j, (s0, e0, seg) in enumerate(segs):
            a = ""
            # 'L' means "this literal's distance from position 0 is known", not "it is AT
            # position 0": '^\\d{3}-...' pins '-' three characters in, and gap_before
            # carries the three. Only the first clause can inherit it.
            if j == 0 and lanch and not out and isinstance(gap, int):
                a += "L"
            # rho only when nothing was stripped after the segment; otherwise the post-loop
            # step attaches it with the trailing width as the gap after.
            if tail and ranch and j == len(segs) - 1 and e0 == len(run):
                a += "R"
            gb = ((gap + s0) if isinstance(gap, int) else None) if j == 0 else s0 - segs[j - 1][1]
            out.append((frozenset([seg]), (not run_restart) if j == 0 else True, a, gb, None))
        if segs:
            gap = len(run) - segs[-1][1]
        elif isinstance(gap, int):
            gap += len(run)                        # a whitespace-only run is still that wide
        run, run_restart, run_start = "", False, -1

    for i, (op, arg) in enumerate(toks):
        k = _opname(op)
        if k == 'LITERAL':
            open_run(i)
            run += chr(arg)
        elif k == 'IN' and _class_sentinel(arg) is not None:
            open_run(i)
            run += _class_sentinel(arg)                  # one positioned character
        elif k in ('ANY', 'IN', 'CATEGORY', 'AT', 'GROUPREF', 'ASSERT', 'ASSERT_NOT'):
            flush()
            bump(0 if k in ('AT', 'ASSERT', 'ASSERT_NOT') else
                 (1 if k in ('ANY', 'IN') else None))
        elif k in ('MAX_REPEAT', 'MIN_REPEAT'):
            mn, mx, sub = arg
            lit = _literal_run(list(sub))
            if mn >= 1 and lit:                          # required repeat of a literal unit
                open_run(i)
                run += lit * mn                          # mn copies are guaranteed & contiguous
                if mx != mn:                             # variable count: the trailing copy can
                    flush()                              #  overlap what follows (ab+c: 'ab','bc'),
                    run, run_restart = lit, True         #  so the next run is NOT orderable after
                    restart_lit = lit
                    gap = None                           #  and the width is no longer known
                    # the trailing copy does NOT start at position 0 even when the repeat does
                    # ('^(ab)+$' matches abab): claiming both L and R on one clause would be
                    # unsound, so the restarted run forfeits L and only the tail can take R.
                    run_start = -1
            else:
                flush()
                bump([(op, arg)])                        # width of the whole repeat node
                if mn >= 1:
                    # one occurrence of `sub` is forced. n=1 means it is the only one, so it
                    # spans both boundaries; n>1 means the first and last copies need not be
                    # the same copy, so the flags are split across two conjuncts.
                    if mx == mn == 1:
                        splice(_clauses(list(sub), lanch and i == 0, ranch and i == last))
                    else:
                        splice(_clauses(list(sub), lanch and i == 0, False))
                        # the last copy's walk adds something only when the right anchor
                        # pins it; otherwise its literals are already asserted by the first
                        # copy's walk, and what follows the repeat follows that copy too
                        tail = (_clauses(list(sub), False, True)
                                if ranch and i == last else [])
                        if tail and mn < 2:
                            # with one guaranteed copy the last copy may BE the first: the
                            # tail walk's clauses can overlap the head walk's, so the tail
                            # must not be ordered after them ('^(a.b)+$' matches 'axb')
                            lits, o, a, gb, ga = tail[0]
                            tail[0] = (lits, False, a, gb, ga)
                        splice(tail)
        elif k == 'SUBPATTERN':
            sub_lit = _literal_run(list(arg[-1]))
            if sub_lit is not None:
                open_run(i)
                run += sub_lit                           # a group of pure literals stays in the run
            else:
                flush()
                bump(list(arg[-1]))
                splice(_clauses(list(arg[-1]), lanch and i == 0, ranch and i == last))
        elif k == 'BRANCH':
            flush()                                      # each branch keeps ALL its necessary
            bump([(op, arg)])
            bl, br = lanch and i == 0, ranch and i == last
            branch_clauses = tuple(tuple(_clauses(list(b), bl, br)) for b in arg[1])  # (DNF)
            if branch_clauses and all(bc == branch_clauses[0] for bc in branch_clauses):
                splice(branch_clauses[0])                # every branch has the SAME necessary
            else:                                        #  literals -> the '|' is irrelevant to
                out.append((Alt(branch_clauses), False, "", None, None))  # inline so they order
        else:
            flush()
            gap = None
    flush(tail=True)
    # Material AFTER the last literal, when its width is known and the pattern is
    # right-anchored, is as expressible as material before one: '^\\d{3}-\\d{4}$' pins
    # '-' three characters from the start and four from the end, giving '___-____'.
    if out and ranch and isinstance(gap, int) and not isinstance(out[-1][0], Alt):
        lits, o, a, gb, _ = out[-1]
        out[-1] = (lits, o, a if "R" in a else a + "R", gb, gap)
    return out

def _dedup(clauses):
    """Remove duplicate clauses, and drop an UNANCHORED, UNPOSITIONED singleton {x} when
    another singleton {y} has x as a substring (%y% implies %x%). A clause that carries an
    anchor or a known gap is never dropped for one that does not: '%y%' implies neither
    'x%' nor '___x'. Operates on (lits, orderable, anch, gap_before, gap_after) tuples;
    Alt clauses are only equality-deduped, never subsumed."""
    # A clause's order and gap are measured from the clause before it. Removing a clause
    # re-measures its successor from an earlier one, so the successor keeps only what still
    # holds: it follows the earlier clause if every removed clause in between did (order is
    # transitive), at a distance no longer known ('q.*ab.*z.*ab.x' had fused 'z' and 'x' one
    # character apart across the removed second 'ab').
    def remeasure(c, chain):
        return (c[0], c[1] and chain, c[2], c[3] if "L" in c[2] else None, c[4])

    def sweep(seq, drop):
        out, chain = [], None                     # chain: orderable through removed clauses
        for c in seq:
            if drop(c):
                chain = c[1] if chain is None else (chain and c[1])
                continue
            out.append(c if chain is None else remeasure(c, chain))
            chain = None
        return out

    seen = set()

    def dup(c):
        k = (c[0], c[2], c[3], c[4])
        if k in seen:
            return True
        seen.add(k)
        return False
    uniq = sweep(clauses, dup)
    singles = [next(iter(c[0])) for c in uniq if isinstance(c[0], frozenset) and len(c[0]) == 1]

    def subsumed(c):
        lits, o, a, gb, ga = c
        positioned = bool(a) or isinstance(gb, int) and gb > 0 or isinstance(ga, int)
        if isinstance(lits, frozenset) and len(lits) == 1 and not positioned:
            x = next(iter(lits))
            return any(x != y and x in y for y in singles)
        return False
    return sweep(uniq, subsumed)

def necessary_clauses(pattern):
    """List of (clause, orderable) tuples; see _clauses. The pattern is read relaxed."""
    if any(_SENT_LO <= ord(c) <= _SENT_HI for c in pattern):
        return []                       # the pattern itself uses the sentinel range
    tok = _RELAXED.set(True)
    try:
        if _declined(pattern):
            return []                   # flags are invisible to the walk -> decline
        toks = _parse(pattern)
    finally:
        _RELAXED.reset(tok)
    return _dedup(_clauses(toks))

def _like_escape(lit):
    if any(c in _SENT_BR for c in lit):               # classes: escape the literal stretches,
        return "".join(_SENT_BR[c] if c in _SENT_BR    # write each bracket out as rendered
                       else _like_escape(c) for c in lit)
    out = lit.replace('\\', '\\\\')
    for ch in like_meta():
        if ch != '\\':
            out = out.replace(ch, '\\' + ch)
    return out.replace("'", "''")

def _like_term(col, lit, anch="", gap_before=None, gap_after=None):
    pre = "" if "L" in anch else ("_" * gap_before if isinstance(gap_before, int) and
                                  gap_before > 0 and "L" in anch else "%")
    body = _like_affix(anch, gap_before, gap_after, [lit])
    return (f"{col} LIKE {_sql_str(body)}"
            + (" ESCAPE '\\'" if _lit_needs_escape(lit) else ""))


def _like_affix(anch, gap_before, gap_after, lits):
    """Render one ordered run: prefix + literals joined by their gaps + suffix.
    A gap of known width becomes that many underscores, which is strictly more selective
    than '%' and -- because it fixes the distance exactly -- cannot let two literals
    overlap, so no separation check is needed across it."""
    if "L" in anch:
        pre = "_" * gap_before if isinstance(gap_before, int) else ""
    else:
        pre = "%"
    if "R" in anch:
        suf = "_" * gap_after if isinstance(gap_after, int) else ""
    else:
        suf = "%"
    return pre + "%".join(_like_escape(l) for l in lits) + suf


def _render_clauses(clauses, col, min_len, min_width=None):
    """Render an AND-list of (lits, orderable, anch, gap_before, gap_after) into a LIKE
    prefilter, or None if no clause yields a literal of length >= min_len. Consecutive
    orderable singletons combine into one ordered pattern; a gap of known width between two
    of them is emitted as underscores, an unknown one as '%'. The run's boundary affixes
    come from its first and last member, so '^\\d{3}-\\d{4}$' renders as '___-____' and
    '^a.*b$' as 'a%b'. An Alt clause renders as an OR of each branch's own prefilter and is
    dropped entirely if ANY branch has no usable literal.

    `min_width` (top level only) is the fewest characters any match has. A run pinned to the
    start and one pinned to the end, each of fixed width, then cannot overlap when the two
    widths sum to at most `min_width`, so they fuse into one ordered LIKE: '^[a-z]+[0-9]+$'
    gives '[a-z]%[0-9]', not '[a-z]%' AND '%[0-9]'."""
    parts, run = [], []                       # run: list of (literal, anch, gap_before, gap_after)
    pinned = {}                               # 'L'/'R' -> (index in parts, core body, width, esc)

    def flush_run():
        if run:
            first, lastc = run[0], run[-1]
            if (not _selective("".join(l for l, _, _, _ in run))
                    and "L" not in first[1] and "R" not in lastc[1]):
                run.clear()                              # wide classes only, unanchored
                return
            body = ""
            if _POSITIONAL_PREFILTER and "L" in first[1]:
                body += "_" * first[2] if isinstance(first[2], int) else ""
            else:
                body += "%"
            for j, (lit, _a, gb, _ga) in enumerate(run):
                if j:
                    body += ("_" * gb) if (_POSITIONAL_PREFILTER and isinstance(gb, int)) else "%"
                body += _like_escape(lit)
            if _POSITIONAL_PREFILTER and "R" in lastc[1]:
                body += "_" * lastc[3] if isinstance(lastc[3], int) else ""
            else:
                body += "%"
            esc = " ESCAPE '\\'" if _lit_needs_escape("".join(l for l, _, _, _ in run)) else ""
            fixed = all(isinstance(gb, int) for _l, _a, gb, _ga in run[1:])
            width = (sum(len(l) for l, _, _, _ in run) + sum(gb for _l, _a, gb, _ga in run[1:] if isinstance(gb, int))
                     + (first[2] if isinstance(first[2], int) else 0)
                     + (lastc[3] if isinstance(lastc[3], int) else 0))
            side = ("L" if "L" in first[1] and "R" not in lastc[1] else
                    "R" if "R" in lastc[1] and "L" not in first[1] else None)
            run.clear()
            if len(body) > _LIKE_MAX:
                return                                   # too long for T-SQL: drop the conjunct
            if _POSITIONAL_PREFILTER and side and fixed and side not in pinned:
                core = body[:-1] if side == "L" else body[1:]    # drop the open end's '%'
                pinned[side] = (len(parts), core, width, esc)
            parts.append(f"({col} LIKE {_sql_str(body)}{esc})")

    for clause, orderable, anch, gb, ga in clauses:
        if isinstance(clause, Alt):                      # nested alternation -> OR of branches
            rendered, ok = [], True
            for bc in clause.branches:
                r = _render_clauses(list(bc), col, min_len)
                if r is None:
                    ok = False
                    break
                if r not in rendered:
                    rendered.append(r)
            if ok:
                flush_run()
                parts.append(rendered[0] if len(rendered) == 1 else "(" + " OR ".join(rendered) + ")")
        elif len(clause) == 1:                           # single necessary literal
            lit = next(iter(clause))
            # a positioned clause is worth keeping even when short: '___' is selective
            positioned = bool(anch) or isinstance(ga, int)
            if len(lit) < min_len and not positioned:
                flush_run()
                continue
            # a literal pinned to the left must START a run; one pinned to the right must END it
            if run and (not orderable or "L" in anch or "R" in run[-1][1]):
                flush_run()
            run.append((lit, anch, gb, ga))
            if "R" in anch or not _ORDERED_FUSION:
                flush_run()
        else:                                            # flat OR-set of single literals
            flush_run()
            if (all(len(l) >= min_len for l in clause)
                    and all(len(_like_affix(anch, gb, ga, [l])) <= _LIKE_MAX for l in clause)):
                parts.append("(" + " OR ".join(
                    f"{col} LIKE {_sql_str(_like_affix(anch, gb, ga, [l]))}"
                    + (" ESCAPE '\\'" if _lit_needs_escape(l) else "")
                    for l in sorted(clause)) + ")")
    flush_run()
    if min_width and "L" in pinned and "R" in pinned:
        (il, cl, wl, el), (ir, cr, wr, er) = pinned["L"], pinned["R"]
        if il != ir and wl + wr <= min_width and len(cl) + 1 + len(cr) <= _LIKE_MAX:
            parts[il] = f"({col} LIKE {_sql_str(cl + '%' + cr)}{el or er})"
            del parts[ir]
    return " AND ".join(parts) if parts else None

def _length_prefilter(pattern, col):
    """A pattern anchored at both ends whose width is fixed admits a length-only prefilter:
    every matching value has exactly that many characters, so LIKE '____' is necessary.
    This is the only prefilter available when the pattern contains no literal at all --
    '^[0-9]{3}$' had none before, and a three-underscore test is highly selective."""
    if _declined(pattern):
        return None
    try:
        toks = _parse(pattern)
    except Exception:
        return None
    toks, lanch, ranch = _strip_outer_anchors(toks)
    if not (lanch and ranch):
        return None
    w = _exact_width(toks)
    if not w or w > _LIKE_MAX:               # T-SQL's limit: longer is an error or, worse,
        return None                          #  silently truncated (measured on SQL Server)
    return "(%s LIKE %s)" % (col, _sql_str("_" * w))


def necessary_prefilter(pattern, col="COL", min_len=1):
    """LIKE prefilter of >=min_len necessary literals (LIKEs written first), or None if none."""
    def render():
        try:
            return _render_clauses(necessary_clauses(pattern), col, min_len,
                                   min_width=_pattern_min_width(pattern) if _CLASSES_DECIDE else None)
        except Exception:
            return None
    out = render()
    if _PREFILTER_CLASSES and not _any_fold(pattern):
        tok = _CLASSES_OFF.set(True)                     # the class-blind walk: before
        try:                                             #  _CLASSES_DECIDE it alone decided
            blind = render()                             #  WHETHER there is a prefilter; now it
        finally:                                         #  is the fallback where the class walk
            _CLASSES_OFF.reset(tok)                      #  finds none (an Alt it must drop)
        out = (out or blind) if (blind or _CLASSES_DECIDE) else None
    return out if out else _length_prefilter(pattern, col)

# =====================================================================================
# 3a. branch split -- top-level alternation A|B|... where only SOME branches translate
# =====================================================================================
def _split_top_or(pattern):
    """Split a regex at top-level '|' (ignoring '|' inside (...) or [...] or after '\\')."""
    parts, buf, depth, inclass, i = [], "", 0, False, 0
    while i < len(pattern):
        c = pattern[i]
        if c == '\\' and i + 1 < len(pattern):
            buf += pattern[i:i + 2]; i += 2; continue
        if inclass:
            buf += c
            if c == ']':
                inclass = False
        elif c == '[':
            inclass = True; buf += c
        elif c == '(':
            depth += 1; buf += c
        elif c == ')':
            depth -= 1; buf += c
        elif c == '|' and depth == 0:
            parts.append(buf); buf = ""
        else:
            buf += c
        i += 1
    parts.append(buf)
    return parts

def _has_backref(pattern):
    """True if the pattern uses a numeric backreference (\\1..\\9) -- distributing a group
    would renumber captures, so we must not expand then."""
    i = 0
    while i < len(pattern):
        if pattern[i] == '\\' and i + 1 < len(pattern):
            if pattern[i + 1].isdigit() and pattern[i + 1] != '0':
                return True
            i += 2; continue
        i += 1
    return False

def _distributable_groups(pattern):
    """All UNQUANTIFIED groups that hold a top-level '|' and are safe to distribute into their
    surrounding context -- a plain (...) or non-capturing (?:...), but NOT a lookaround
    (?=..)/(?!..)/(?<..) (zero-width) and NOT a quantified group ((..)+ etc, where A(B|C)*D !=
    ABD|ACD). Returns a list of (pre, [inner_alt, ...], post) for the distributive law
    A(B|C)D -> ABD|ACD, sorted OUTERMOST/leftmost first (distributing an inner group first would
    copy the outer group's sibling branches into every alternative -> redundant duplicates)."""
    i, inclass = 0, False
    stack = []                                           # per open group: [open_i, content_start, distributable, bar_positions]
    candidates = []                                      # (open_i, pre, alts, post) for each distributable group
    while i < len(pattern):
        c = pattern[i]
        if c == '\\' and i + 1 < len(pattern):
            i += 2; continue
        if inclass:
            if c == ']':
                inclass = False
            i += 1; continue
        if c == '[':
            inclass = True; i += 1; continue
        if c == '(':
            distributable, cstart = True, i + 1
            if pattern[i + 1:i + 3] == '?:':
                cstart = i + 3
            elif pattern[i + 1:i + 2] == '?':            # ?=, ?!, ?<=, ?<!, ?P<name>, ... -> keep
                distributable = False
            stack.append([i, cstart, distributable, []])
            i += 1; continue
        if c == ')':
            open_i, cstart, distributable, bars = stack.pop()
            if pattern[i + 1:i + 2] in ('*', '+', '?', '{'):   # quantified group -> don't distribute
                distributable = False
            if distributable and bars:
                inner = pattern[cstart:i]
                cuts = [b - cstart for b in bars] + [len(inner)]
                alts, prev = [], 0
                for cut in cuts:
                    alts.append(inner[prev:cut]); prev = cut + 1
                candidates.append((open_i, pattern[:open_i], alts, pattern[i + 1:]))
            i += 1; continue
        if c == '|' and stack:
            stack[-1][3].append(i)                       # top-level '|' of the innermost open group
        i += 1
    candidates.sort(key=lambda t: t[0])                  # smallest open index = outermost/leftmost
    return [c[1:] for c in candidates]

# Work budget for the branch split. _expand_alternatives caps the number of ALTERNATIVES,
# but not the work of choosing them: every candidate scans every distributable group and
# re-parses and re-analyses each resulting sub-pattern. On a long pattern with dozens of
# nested groups that is hundreds of thousands of parses -- community regex 6415, a cron
# expression, ran for over 13 minutes. Past the budget the split is abandoned and the
# caller falls back to the single-predicate prefilter, which is sound. The widest split in
# the measured workload needs at most 1,356 sub-evaluations (pattern _0357), so the budget never binds there.
_SPLIT_WORK_CAP = 2_000


class _SplitBudget(Exception):
    pass


def _productive_split(subs, min_len, work=None):
    """True if splitting a pattern into `subs` is worth it: some sub becomes exactly translatable
    (drops its regex) OR the subs yield DIFFERENT necessary-literal prefilters. If every sub has
    the SAME prefilter and none is exact, splitting only duplicates that prefilter and multiplies
    the regex recheck -- so keep the alternation inside one regexp_like instead (nested-Alt)."""
    if work is not None:
        work[0] += len(subs)
        if work[0] > _SPLIT_WORK_CAP:
            raise _SplitBudget()
    sigs = set()
    for s in subs:
        if exact_like(s, "C") is not None:
            return True
        sigs.add(necessary_prefilter(s, "C", min_len))
    return len(sigs) > 1

def _choose_split(pattern, min_len, work=None, flag=""):
    """Pick how to break `pattern` into alternatives, or None to keep it whole. Prefers a true
    top-level '|'; else the outermost distributable group. A split is taken only when
    _productive_split says it helps."""
    tops = _split_top_or(pattern)
    if len(tops) > 1:
        return tops if _productive_split([flag + t for t in tops], min_len, work) else None
    for pre, alts, post in _distributable_groups(pattern):
        subs = [pre + a + post for a in alts]
        if _productive_split([flag + t for t in subs], min_len, work):
            return subs
    return None

def _expand_alternatives(pattern, cap=4096, min_len=1, flag=""):
    """Expand a regex into the list of top-level alternatives, distributing each unquantified
    alternation group into its surrounding context (distributive law A(B|C)D -> ABD|ACD) BUT
    only when the split is productive (see _productive_split): e.g.
    x(ab.*cd|[^z]ef.*gh)y -> ['xab.*cdy', 'x[^z]ef.*ghy'], while an inner alternation whose
    branches share one prefilter (an(...(X|Y)...|can) 's (X|Y)) is left intact. Sound. Returns
    None if it would exceed `cap` alternatives (caller falls back to the nested-Alt prefilter,
    still sound) or if backreferences make expansion unsafe."""
    if _has_backref(pattern):
        return None
    out, stack, work = [], [pattern], [0]
    while stack:
        pat = stack.pop()
        try:
            split = _choose_split(pat, min_len, work, flag)
        except _SplitBudget:
            return None
        if split is None:
            out.append(pat)
        else:
            stack.extend(reversed(split))
        if len(out) + len(stack) > cap:
            return None
    seen, uniq = set(), []                               # drop duplicate alternatives (e.g. from
    for p in out:                                        # identical branches like (a|a) )
        if p not in seen:
            seen.add(p); uniq.append(p)
    return uniq

def branch_split(pattern, col="COL", min_len=1):
    """For a top-level alternation A|B|..., translate EACH branch independently and OR them --
    sound because regexp_like(col,'A|B') == regexp_like(col,'A') OR regexp_like(col,'B'). Each
    branch goes as far as it can: an exactly-translatable branch -> LIKE (no regex); a branch
    with a necessary literal -> (ordered prefilter AND REGEXP_LIKE(branch)); an untranslatable
    branch -> REGEXP_LIKE(branch). This is strictly more selective than one OR of single
    per-branch representatives, because each branch keeps ALL its literals, in order (e.g.
    by.*to|[^ioc]your.*can -> (%by%to%) OR (%your%can% AND REGEXP_LIKE([^ioc]your.*can))).
    Returns (predicate, status) with status in complete/partial, or None if there is no
    distributable alternation or nothing translated.

    Alternations are first expanded into full top-level alternatives (the distributive law
    A(B|C)D -> ABD|ACD), so a nested group is fused into its context -- e.g.
    x(ab.*cd|[^z]ef.*gh)y -> (%xab%cdy%) OR (%x%ef%ghy% AND REGEXP_LIKE(x[^z]ef.*ghy))."""
    # A leading flag group is global: it is peeled off before the text is split and put back
    # on every piece, so no piece is translated (or rechecked) under the wrong reading.
    _fl, body, flag = _lead_flags(pattern)
    body = _scope_flags(body)
    if body is None or "\\Q" in body:
        return None
    pieces = _expand_alternatives(body, min_len=min_len, flag=flag)
    if pieces is None or len(pieces) < 2:
        return None
    pieces = [flag + p for p in pieces]
    clauses, translated_any, all_complete = [], False, True
    for piece in pieces:
        ex = exact_like(piece, col)
        if ex is not None:
            clauses.append(ex); translated_any = True
            continue
        all_complete = False                             # this branch still needs a regex recheck
        pf = necessary_prefilter(piece, col, min_len=min_len)
        esc = _sql_quote(piece)
        if pf is not None:
            clauses.append(f"({pf} AND REGEXP_LIKE({col}, {_reg_lit(piece)}))"); translated_any = True
        else:
            clauses.append(f"REGEXP_LIKE({col}, {_reg_lit(piece)})")
    if not translated_any:
        return None
    return " OR ".join(clauses), ('complete' if all_complete else 'partial')

# =====================================================================================
# 3b. classify one predicate and 4. the ONE major entry function
# =====================================================================================
def _classify_predicate(pattern, col, min_len=1):
    """Return (predicate_sql, status) for a single regexp_like(col, pattern).
    complete -> exact LIKE; partial -> prefilter or branch-split; impossible -> keep regex."""
    ex = exact_like(pattern, col)
    if ex is not None:
        return ex, 'complete'
    bs = branch_split(pattern, col, min_len=min_len)         # top-level alternation: distribute
    if bs is not None:                                        # the rewrite over each branch first
        return bs                                             #  (returns (predicate, status))
    pf = necessary_prefilter(pattern, col, min_len=min_len)
    esc = _sql_quote(pattern)
    if pf is not None:
        return f"{pf} AND REGEXP_LIKE({col}, {_reg_lit(pattern)})", 'partial'
    return f"REGEXP_LIKE({col}, {_reg_lit(pattern)})", 'impossible'

def translate_query(query, min_len=1, engine="postgres"):
    """THE entry point. Rewrite every regexp_like(col,'pat') in `query`; return
    (rewritten_query, overall_status) with status in complete/partial/impossible.

    `engine` selects the LIKE metacharacter set (see _LIKE_META). 'postgres' is the
    default and reproduces this translator's output from before the switch existed;
    'sqlserver' additionally escapes a literal '[', without which the emitted predicate
    silently means something different in T-SQL."""
    token = _ENGINE.set((engine or "postgres").lower())
    try:
        return _translate_query(query, min_len)
    finally:
        _ENGINE.reset(token)


def _translate_query(query, min_len=1):
    statuses = []

    def repl(m):
        col = m.group(1)
        pattern = _unescape(m.group(3), m.group(2))
        tok = set_pattern_flags(m.group(5))          # group 5 = flag string, None if absent
        try:
            pred, st = _classify_predicate(pattern, col, min_len=min_len)
        finally:
            _PATTERN_FLAGS.reset(tok)
        statuses.append(st)
        # parenthesised: spliced in place, the rewrite must keep its meaning under a NOT or
        # beside other conjuncts ('NOT a OR b' is not 'NOT (a OR b)')
        return f"({pred})"

    rewritten = _regexp_like_re().sub(repl, query)
    if not statuses:
        overall = 'no regexp_like found'
    elif all(s == 'complete' for s in statuses):
        overall = 'complete'
    elif any(s in ('partial', 'complete') for s in statuses) and any(s != 'impossible' for s in statuses):
        overall = 'partial' if any(s == 'partial' for s in statuses) else 'complete'
    else:
        overall = 'impossible'
    return rewritten, overall


if __name__ == "__main__":
    for q in [
        r"select * from bird_text where regexp_like(content,'(overturned|jackknifed)[^.]{0,30}(I-[0-9]{1,3}|US-[0-9]{1,3})')",
    ]:
        rw, st = translate_query(q)
        print(f"[{st:10}] {rw}")
