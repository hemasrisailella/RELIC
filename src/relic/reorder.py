
import os
import sys

from .translate import _like_escape
from . import db as _pgdb
import re as _re                                            # noqa: E402

_re_like = _re.compile(r"\bLIKE\b", _re.IGNORECASE)


# ---------------------------------------------------------------- predicate SQL builders
def _like_arm(col, lit):
    esc = _like_escape(lit)
    tail = " ESCAPE '\\'" if any(c in lit for c in "%_\\") else ""
    return f"{col} LIKE '%{esc}%'{tail}"


def _clause_sql(col, arms):
    if len(arms) == 1:
        return _like_arm(col, arms[0])
    return "(" + " OR ".join(_like_arm(col, a) for a in arms) + ")"


# ---------------------------------------------------------------- complete-rewrite OR terms
def _split_top_level(expr, op=" OR "):
    """Split on `op` at paren depth 0, respecting single-quoted literals.

    This is how Stage 2 reads Stage 1's predicate WITHOUT re-translating it. The translator
    emits every clause parenthesised and self-contained, so a depth-0 split is lossless, and
    both AND and OR are commutative so reordering the pieces preserves meaning.
    """
    k = len(op)
    terms, buf, depth, in_str, i, n = [], [], 0, False, 0, len(expr)
    while i < n:
        ch = expr[i]
        if in_str:
            if ch == "'":
                if i + 1 < n and expr[i + 1] == "'":
                    buf.append("''"); i += 2; continue
                in_str = False
            buf.append(ch); i += 1; continue
        if ch == "'":
            in_str = True; buf.append(ch); i += 1; continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and expr[i:i + k].upper() == op:
            terms.append("".join(buf).strip()); buf = []; i += k; continue
        buf.append(ch); i += 1
    tail = "".join(buf).strip()
    if tail:
        terms.append(tail)
    return terms


def _unwrap(expr):
    """Strip one MATCHING outer paren pair, if it encloses the whole expression."""
    e = expr.strip()
    if not (e.startswith("(") and e.endswith(")")):
        return e
    depth, in_str, i = 0, False, 0
    while i < len(e):
        ch = e[i]
        if in_str:
            if ch == "'":
                if i + 1 < len(e) and e[i + 1] == "'":
                    i += 2; continue
                in_str = False
            i += 1; continue
        if ch == "'":
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and i != len(e) - 1:
                return e                       # the opener closes early -> not a wrapper
        i += 1
    return e[1:-1].strip()


def _split_top_level_or(expr):
    """Split a flat `OR` of self-contained clauses into its terms.

    A *complete* translation is built as `' OR '.join(clauses)` where every clause is
    parenthesised and self-contained (rule_based_translation._pattern_to_like_clauses), so
    splitting at depth-0 ` OR ` is lossless and OR's commutativity makes reordering safe.
    Parens and single-quoted literals are tracked, because a LIKE pattern may itself contain
    the text ` OR ` (and `''` is an escaped quote inside one).
    """
    terms, buf, depth, in_str, i, n = [], [], 0, False, 0, len(expr)
    while i < n:
        ch = expr[i]
        if in_str:
            if ch == "'":
                if i + 1 < n and expr[i + 1] == "'":      # '' -> literal quote, stays inside
                    buf.append("''"); i += 2; continue
                in_str = False
            buf.append(ch); i += 1; continue
        if ch == "'":
            in_str = True; buf.append(ch); i += 1; continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and expr[i:i + 4].upper() == " OR ":
            terms.append("".join(buf).strip()); buf = []; i += 4; continue
        buf.append(ch); i += 1
    tail = "".join(buf).strip()
    if tail:
        terms.append(tail)
    return terms


def _term_cost(term):
    """Structural cost of one OR term: how many LIKE/NOT LIKE operators it applies.
    A plain `(col LIKE '%x%')` costs 1; an exclusion term `((col LIKE '%x%') AND col NOT
    LIKE '%y%' ...)` costs more. Exact and free -- no cost model needed."""
    return max(1, len(_re_like.findall(term)))





FORCE_MECHANISM = {"postgres": ["offset0"], "sqlserver": ["offset0", "case"]}


def force_case_where(like_part, regex_part, engine="postgres"):
    """Order-forcing as a WHERE clause (portable; the only option on SQL Server).

    T-SQL has no boolean type, so a CASE cannot *be* the predicate there: it must yield a
    value that is then compared. PostgreSQL takes the boolean form directly."""
    if engine == "postgres":
        return f"CASE WHEN ({like_part}) THEN ({regex_part}) ELSE false END"
    return (f"CASE WHEN ({like_part}) THEN (CASE WHEN ({regex_part}) THEN 1 ELSE 0 END) "
            f"ELSE 0 END = 1")


def force_offset0_query(table, like_part, regex_part, select="*", engine="postgres"):
    """Order-forcing as a subquery fence. Returns a whole query, not a WHERE clause -- the
    fence changes the query's shape, so it cannot be spliced into one.

    T-SQL has no bare OFFSET: it is part of the ORDER BY clause, so the fence needs a
    dummy `ORDER BY (SELECT NULL)` to be syntactically legal. That ordering is never
    materialised -- it compiles to the same Top operator TOP/FETCH NEXT produce."""
    if engine == "sqlserver":
        inner = (f"SELECT * FROM {table} WHERE {like_part} "
                 f"ORDER BY (SELECT NULL) OFFSET 0 ROWS")
    else:
        inner = f"SELECT * FROM {table} WHERE {like_part} OFFSET 0"
    return f"SELECT {select} FROM ({inner}) _pf WHERE {regex_part}"


_REGEXP_LIT = _re.compile(r"REGEXP_LIKE\(\s*[^,]+,\s*N?'((?:[^']|'')*)'", _re.IGNORECASE)


def _alternation_defect_exposed(regex_part):
    """True if a residual REGEXP_LIKE's pattern opens with '^' and has a top-level '|'."""
    from .translate import _lead_flags, _split_top_or
    for m in _REGEXP_LIT.finditer(regex_part or ""):
        body = _lead_flags(m.group(1).replace("''", "'"))[1]
        if body.startswith("^") and len(_split_top_or(body)) > 1:
            return True
    return False


def _choose_forced(conn, pgdb, table, select, engine, plain_where, like_part, regex_part,
                   like_conjuncts, res, regex_conjuncts=None, force_case=False):
    """Build every candidate form and pick one, EXPLAIN-only and do-no-harm.

    Shared by optimize() and optimize_stage1() so the forcing decision is identical however
    the predicate was produced. The forcing mechanism is chosen by ENGINE, not index regime
    (see FORCE_MECHANISM); a candidate is taken only if it loses neither the index nor the
    parallel Gather the plain plan had -- the two measured ways forcing backfires.
    """
    regex_conjuncts = regex_conjuncts if regex_conjuncts is not None else [{"sql": regex_part, "sel": 0.0}]
    # --- build every candidate, then pick (EXPLAIN-only, do-no-harm).
    # The forcing mechanism is chosen by ENGINE, not by index regime: on PostgreSQL the
    # OFFSET 0 fence dominates CASE in both regimes (see FORCE_MECHANISM). A candidate is
    # only taken if it loses neither the index nor the parallel Gather that the plain plan
    # had -- the two ways a forced order has been measured to backfire.
    plain_query = f"SELECT {select} FROM {table} WHERE {plain_where}"
    case_where = force_case_where(like_part, regex_part, engine)
    off0_query = force_offset0_query(table, like_part, regex_part, select, engine)
    prefs = FORCE_MECHANISM.get(engine) or ["case"]
    if isinstance(prefs, str):                      # tolerate the old scalar form
        prefs = [prefs]

    feats = pgdb.plan_features(conn, table, plain_where, select)
    cand = {"plain": {"query": plain_query, "where": plain_where, "feats": feats}}
    # Probe every candidate on every engine. SQL Server IS probeable -- SHOWPLAN_XML
    # compiles without executing, exactly as EXPLAIN does -- so the old "no local probe"
    # branch that assumed forcing was safe on SQL Server is gone. It mattered: the fence
    # silently drops the exchange there, which an unprobed path could never notice.
    for key, q, wh in (("case", f"SELECT {select} FROM {table} WHERE {case_where}", case_where),
                       ("offset0", off0_query, None)):
        try:
            f = (pgdb.plan_features(conn, table, wh, select) if wh is not None
                 else pgdb.plan_features_query(conn, q))
        except Exception:
            f = None                                # unprobeable candidate is never chosen
        cand[key] = {"query": q, "where": wh, "feats": f}

    def _safe(ff):
        """Do-no-harm: keep a candidate only if it costs neither the index nor the
        parallelism the plain plan had."""
        if ff is None:
            return False
        return (not (feats["index"] and not ff["index"])
                and not (feats["parallel"] and not ff["parallel"]))

    mech, forced, ff = None, None, None
    rejected = []
    if engine == "sqlserver" and not force_case:
        
        passing = [m for m in prefs if cand.get(m) is not None and _safe(cand[m]["feats"])]
        rejected = [(m, cand[m]["feats"]) for m in prefs
                    if cand.get(m) is not None and m not in passing]
        if passing:
            def _cost(m):
                f = cand[m]["feats"]
                return (f.get("cost") if f.get("cost") is not None else float("inf"), prefs.index(m))
            m = min(passing, key=_cost)
            mech, forced, ff = m, cand[m], cand[m]["feats"]
    else:
        for m in prefs:
            c = cand.get(m)
            if c is None:
                continue
            if _safe(c["feats"]) or force_case:
                mech, forced, ff = m, c, c["feats"]
                break
            rejected.append((m, c["feats"]))
    
    if forced is None and engine == "sqlserver" and _alternation_defect_exposed(regex_part):
        probed = [m for m in prefs if cand.get(m) is not None and cand[m]["feats"] is not None]
        if probed:                                  # cheapest forced form, as the hybrid does
            m = min(probed, key=lambda m: (cand[m]["feats"].get("cost") or float("inf"), prefs.index(m)))
            mech, forced, ff = m, cand[m], cand[m]["feats"]
    use_forced = forced is not None

    if use_forced:
        final = forced["where"] if forced["where"] else plain_where
        final_query = forced["query"]
        why = ("" if not rejected else
               " after " + ", ".join(f"{m} rejected" for m, _ in rejected))
        mode = (f"{mech} (forces LIKE-first; keeps index={ff['index']} "
                f"parallel={ff['parallel']}){why}")
    else:
        mech = prefs[0]
        ff = cand.get(mech, {}).get("feats")
        final, final_query = plain_where, plain_query
        if ff and feats["index"] and not ff["index"]:
            mode = f"plain ({mech} would de-sarg the index -> keep plain)"
        elif ff and feats["parallel"] and not ff["parallel"]:
            mode = f"plain ({mech} would drop the parallel Gather -> keep plain)"
        elif ff is None:
            mode = f"plain (no plan probe for engine '{engine}')"
        else:
            mode = "plain (forcing not taken)"

    res.update(
        mode=mode,
        index_used=feats["index"],
        parallel=feats["parallel"],
        forced_parallel=(ff["parallel"] if ff else None),
        forced_index=(ff["index"] if ff else None),
        like_order=[{"sql": c["sql"], "sel": round(c["sel"], 6),
                     "arms": [(lit, round(s, 6)) for lit, s in c["arms"]]}
                    for c in like_conjuncts],
        regex_order=[(c["sql"], round(c["sel"], 6)) for c in regex_conjuncts],
        plain_where=plain_where,
        plain_query=plain_query,
        final_where=final,
        final_query=final_query,
        engine=engine,
        mechanism=mech,
        candidates={k: {"query": v["query"], "where": v["where"], "feats": v["feats"]}
                    for k, v in cand.items()},
    )
    return res


def optimize_stage1(conn, table, col, where_sql, status, select="*", engine="postgres",
                    db=None):
    
    pgdb = db if db is not None else _pgdb_default
    res = {"table": table, "col": col, "status": status}
    n = pgdb.reltuples(conn, table)

    if status == "complete":
        terms = _split_top_level_or(where_sql)
        if len(terms) < 2:
            res.update(final_where=where_sql, mode="plain (complete LIKE, single term)")
            return res
        info = [(t, pgdb.estimate_selectivity(conn, table, t, n), _term_cost(t)) for t in terms]
        info.sort(key=lambda x: -(x[1] / x[2]))
        res.update(final_where=" OR ".join(t for t, _, _ in info),
                   plain_where=where_sql,
                   mode=f"plain (complete LIKE, no regex; {len(terms)} OR-arms ordered by est. selectivity)",
                   or_order=[{"sql": t, "sel": round(sel, 6), "cost": c} for t, sel, c in info])
        return res

    conj = _split_top_level(where_sql, " AND ")
    like_conj = [c for c in conj if "REGEXP_LIKE" not in c.upper()]
    regex_conj = [c for c in conj if "REGEXP_LIKE" in c.upper()]

    if not like_conj:
        # a branch split: top-level OR of self-contained (LIKEs AND regex) groups. We may
        # reorder the branches, but not take them apart -- each carries its own residual.
        terms = _split_top_level_or(where_sql)
        if len(terms) < 2:
            res.update(final_where=where_sql, mode="plain (nothing to reorder)")
            return res
        info = [(t, pgdb.estimate_selectivity(conn, table, t, n)) for t in terms]
        info.sort(key=lambda x: -x[1])                    # OR: most-matching branch first
        ordered = " OR ".join(t for t, _ in info)
        res.update(final_where=ordered, plain_where=where_sql,
                   mode=f"plain (branch split; {len(terms)} branches ordered by est. selectivity)",
                   or_order=[{"sql": t, "sel": round(sel, 6)} for t, sel in info])
        return res

    # prefilter shape: rank the LIKE conjuncts, order arms inside each, keep the regex last
    infos = []
    for c in like_conj:
        arms = _split_top_level_or(_unwrap(c))
        if len(arms) > 1:
            ai = [(a, pgdb.estimate_selectivity(conn, table, a, n)) for a in arms]
            ai.sort(key=lambda x: -x[1])                  # OR: most-matching arm first
            sql = "(" + " OR ".join(a for a, _ in ai) + ")"
        else:
            ai, sql = [(c, pgdb.estimate_selectivity(conn, table, c, n))], c
        infos.append({"sql": sql, "sel": pgdb.estimate_selectivity(conn, table, sql, n),
                      "arms": ai})
    infos.sort(key=lambda c: (c["sel"] - 1) / max(1, len(c["arms"])))
    like_part = " AND ".join(c["sql"] for c in infos)
    regex_part = " AND ".join(regex_conj)
    plain_where = f"{like_part} AND {regex_part}"
    return _choose_forced(conn, pgdb, table, select, engine, plain_where, like_part,
                          regex_part, infos, res)


# ---------------------------------------------------------------- the reordering pass
def optimize_query(conn, query, min_len=1):
    """Parse a `SELECT ... FROM t WHERE regexp_like(col,'pat') ...` query, optimize the
    predicate order, and splice the optimized WHERE back in. Returns (final_query, result).
    The query's own select-list drives the parallelism probe (so `count(*)` and `*` differ)."""
    mt = _FROM.search(query)
    mr = _REGEXP_LIKE.search(query)
    if not (mt and mr):
        raise ValueError("expected a query with FROM <table> and regexp_like(col,'pat')")
    table, col, pattern = mt.group(1), mr.group(1), mr.group(3)
    ms = _SELECT.search(query)
    select = ms.group(1).strip() if ms else "*"
    res = optimize(conn, table, col, pattern, min_len=min_len, select=select)
    # replace the original regexp_like(...) predicate with the optimized WHERE body
    final_query = query[:mr.start()] + res["final_where"] + query[mr.end():]
    return final_query, res
