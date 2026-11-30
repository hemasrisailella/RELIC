from __future__ import annotations
import os, sys

# Import the PACKAGE module, not the bare one. `from regex_translator import ...` after a
# sys.path insert creates a SECOND module object distinct from relic.translate,
# with its own _ENGINE contextvar -- so the engine that stage1_convert sets (on the package
# instance) was invisible here and the SQL Server '[' escaping never reached the emitted
# predicate. PostgreSQL is the default on both instances, so its output is unchanged.
from .translate import (          # one module object, so the _ENGINE contextvar is shared
    exact_like, branch_split, necessary_prefilter, _sql_quote, _reg_lit, _regexp_like_re, _unescape,
    superset_like, dot_is_exact,
    _ENGINE,
)


def classify(pattern, col="COL", min_len=1):
    """(predicate_sql, status, form) with status in complete/partial/impossible.
    `form` names which rule produced it, for logging and for Stage 2's decomposition."""
    ex = exact_like(pattern, col)
    if ex is not None:
        return ex, "complete", "exact"

    bs = branch_split(pattern, col, min_len=min_len)
    if bs is not None and bs[1] == "complete":
        return bs[0], "complete", "branch-split-complete"     # residual eliminated: always take

    esc = _sql_quote(pattern)

    # SUPERSET PREFILTER. exact_like declined, and when the ONLY reason is the dot rule
    # (SQL Server's '.' excludes newline, LIKE's '_' does not) the same enumeration is
    # still a sound NECESSARY condition -- it accepts strings the regex rejects, never
    # the reverse. Conjoining the residual regex makes it exact again. Preferred over
    # necessary_prefilter because it is never looser (the literal walk reads '.' only as a
    # width, so its clauses also hold with '.' read as any character, which is exactly what
    # this enumeration accepts) and often tighter: for 'x.+y' it yields '%x_%y%' where the
    # literal-run prefilter yields '%x%y%' (it also keeps whitespace the walk trims).
    if not dot_is_exact():
        sp = superset_like(pattern, col)
        if sp is not None:
            return f"({sp}) AND REGEXP_LIKE({col}, {_reg_lit(pattern)})", "partial", "superset-prefilter"

    pf = necessary_prefilter(pattern, col, min_len=min_len)
    if pf is not None:
        return f"{pf} AND REGEXP_LIKE({col}, {_reg_lit(pattern)})", "partial", "prefilter"

    if bs is not None:
        return bs[0], "partial", "branch-split"               # fallback: no prefilter available

    return f"REGEXP_LIKE({col}, {_reg_lit(pattern)})", "impossible", "none"


def translate_query(query, min_len=1, engine="postgres"):
    """Rewrite every regexp_like(col,'pat') in `query`; return (query, status).
    Mirrors regex_translator.translate_query, with the policy above."""
    token = _ENGINE.set((engine or "postgres").lower())
    try:
        statuses, forms = [], []

        def repl(m):
            col = m.group(1)
            pat = _unescape(m.group(3), m.group(2))
            pred, st, form = classify(pat, col, min_len=min_len)
            statuses.append(st); forms.append(form)
            # parenthesised: spliced in place, the rewrite must keep its meaning under a NOT or
            # beside other conjuncts ('NOT a OR b' is not 'NOT (a OR b)')
            return f"({pred})"

        out = _regexp_like_re().sub(repl, query)
        if not statuses:
            return out, "no regexp_like found"
        if all(s == "complete" for s in statuses):
            return out, "complete"
        if any(s in ("complete", "partial") for s in statuses):
            return out, "partial" if any(s == "partial" for s in statuses) else "complete"
        return out, "impossible"
    finally:
        _ENGINE.reset(token)

