#!/usr/bin/env python3
"""BLARE's regex decomposition, reimplemented as a prefilter source for RELIC's pipeline.

BLARE (Zhang et al., "Exploiting Structure in Regular Expression Queries", SIGMOD 2023)
decomposes a regex into  prefix . S . suffix  -- the 3-WAY SPLIT, with the literal prefix
and suffix maximised -- finds both literals by substring search and then runs the regex
engine only on the text BETWEEN them (RE2::FullMatch of S on that substring), retrying on
further occurrences. The MULTI-WAY SPLIT is the full recursive decomposition, extracting
every string literal in the query; BLARE matches each regex component on the text between
consecutive literals.

What this module does NOT reproduce: a single SQL predicate cannot confine REGEXP_LIKE to
the text between literal occurrences (a literal may occur more than once), so the residual
below is the WHOLE regex. The SQL arms therefore compare the decompositions as prefilters
on the same engine, not BLARE's matcher (that is run natively on BLARE's own benchmark,
data/baselines/blare_compare/blare_e2e).

BLARE's decomposition as RELIC's prefilter source, so that the two approaches
are compared on decomposition quality with the execution engine held constant. This module
emits the decomposition as a SQL predicate:

    3-way      (col LIKE '%<prefix>%') AND (col LIKE '%<suffix>%') AND REGEXP_LIKE(col, R)
    multi-way  one LIKE per extracted literal, AND REGEXP_LIKE(col, R)

Anchors are honoured: '^' makes the prefix 'lit%' (SARGable) and '$' makes the suffix
'%lit', which is BLARE's decomposition at its most favourable on an indexed column.

SOUNDNESS. Only literal runs at the TOP LEVEL of the concatenation are taken. A literal
inside an alternation or under a min=0 quantifier is not necessary -- requiring it would
drop rows -- so the walk never descends into BRANCH or into a repeat that may match empty.
Every emitted LIKE is therefore implied by the regex, and the residual REGEXP_LIKE keeps
the rewrite exact regardless.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import sre_parse

MAXREPEAT = sre_parse.MAXREPEAT


def _opname(op):
    return op.name if hasattr(op, "name") else str(op).split(".")[-1]


def top_level_runs(pattern):
    """Maximal literal runs at the top level, in order, with anchor flags.

    Returns (runs, anchored_start, anchored_end) where runs is a list of (text, idx) and
    idx is the run's position in the token stream, used only to tell first/last apart.
    """
    try:
        toks = list(sre_parse.parse(pattern))
    except Exception:
        return [], False, False
    runs, cur, astart, aend = [], "", False, False
    for i, (op, arg) in enumerate(toks):
        k = _opname(op)
        if k == "LITERAL":
            cur += chr(arg)
            continue
        if cur:
            runs.append(cur); cur = ""
        if k == "AT":
            a = _opname(arg)
            if a in ("AT_BEGINNING", "AT_BEGINNING_STRING"):
                astart = (i == 0)
            elif a in ("AT_END", "AT_END_STRING"):
                aend = (i == len(toks) - 1)
        # every other token (IN, MAX_REPEAT, SUBPATTERN, BRANCH, ...) just breaks the run
    if cur:
        runs.append(cur)
    return runs, astart, aend


def three_way(pattern):
    """BLARE's 3-way split: (prefix, suffix, anchored_start, anchored_end).

    The prefix is the literal run at the very start of the pattern and the suffix the one
    at the very end; either may be empty, which is the case BLARE handles by falling back
    to the multi-way split.
    """
    try:
        toks = list(sre_parse.parse(pattern))
    except Exception:
        return "", "", False, False
    runs, astart, aend = top_level_runs(pattern)
    if not runs:
        return "", "", astart, aend
    # the prefix counts only if the pattern BEGINS with it (after an optional '^')
    j = 0
    if toks and _opname(toks[0][0]) == "AT":
        j = 1
    pre = runs[0] if (len(toks) > j and _opname(toks[j][0]) == "LITERAL") else ""
    e = len(toks) - 1
    if toks and _opname(toks[e][0]) == "AT":
        e -= 1
    suf = runs[-1] if (e >= 0 and _opname(toks[e][0]) == "LITERAL") else ""
    if pre and suf and len(runs) == 1:          # one run only: it is both; keep it as prefix
        suf = ""
    return pre, suf, astart, aend


def multi_way(pattern):
    """BLARE's multi-way split: every top-level literal run."""
    runs, _, _ = top_level_runs(pattern)
    return runs


def runs_with_anchors(pattern):
    """Literal runs with per-run anchor flags.

    A '^' only anchors the FIRST run when nothing stands between them, and '$' only the
    LAST run likewise: in '^.*SS.*$' the '.*' separates both anchors from the literal, so
    'SS' is an ordinary substring and must be emitted as '%SS%', not as 'SS'. Treating the
    pattern-level anchor flags as if they applied to the nearest run emits a whole-string
    equality and silently drops every matching row.
    """
    try:
        toks = list(sre_parse.parse(pattern))
    except Exception:
        return []
    runs, cur, start = [], "", None
    for i, (op, arg) in enumerate(toks):
        if _opname(op) == "LITERAL":
            if not cur:
                start = i
            cur += chr(arg)
            continue
        if cur:
            runs.append([cur, start, i - 1]); cur = ""
    if cur:
        runs.append([cur, start, len(toks) - 1])
    if not runs:
        return []
    lo = 1 if (toks and _opname(toks[0][0]) == "AT"
               and _opname(toks[0][1]) in ("AT_BEGINNING", "AT_BEGINNING_STRING")) else 0
    hi = len(toks) - 2 if (toks and _opname(toks[-1][0]) == "AT"
                           and _opname(toks[-1][1]) in ("AT_END", "AT_END_STRING")) else len(toks) - 1
    out = []
    for text, a, b in runs:
        out.append((text, a == lo and lo != 0, b == hi and hi != len(toks) - 1))
    return out


if __name__ == "__main__":
    # BLARE paper, Example 3 (Section 3.1): validates the decomposition against the paper.
    R = r" replacing VM \(VmId=([a-z0-9\-]+), VmName=us-east-X-([a-z0-9]+)-vm "
    pre, suf, a1, a2 = three_way(R)
    print("paper Example 3")
    print(f"   3-way prefix : {pre!r}")
    print(f"         expected: ' replacing VM (VmId=('")
    print(f"   3-way suffix : {suf!r}")
    print(f"         expected: ')-vm '")
    print(f"   multi-way    : {multi_way(R)!r}")
    print(f"         paper's 5-way middle: ') VmName=us-east-X-('")
    print()
    for p in ["foo.*bar", "^abc.{2}def$", "(foo|bar)baz", "a(bc)?d", "[LIVM][PQ]xy",
              "express.*requests.*deposits", "abc", ".*", "a.c",
              "^.*SS.*$", "^abc$", "^abc.*", ".*abc$", "^a.*b$"]:
        print(f"   {p:28} 3way={three_way(p)[:2]!r:30} anchored_runs={runs_with_anchors(p)!r}")

