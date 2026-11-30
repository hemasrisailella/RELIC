#!/usr/bin/env python3
"""Head-to-head: RELIC's decomposition vs BLARE's, with the engine held constant.

BLARE's decomposition as the prefilter source. Same 50 patterns
per dataset as the earlier pilot (qids read straight from pilot_<ds>.csv), same SQL Server,
same table, with-index regime, warm cache. The ONLY thing that differs between arms is
where the LIKE prefilter came from.

  orig     select * from t where regexp_like(col, R)
  relic    Stage 1 + Stage 2 as deployed
  blare3   BLARE 3-way split   : prefix/suffix containment AND residual regex
  blareM   BLARE multi-way     : every top-level literal  AND residual regex

BLARE's bandit picks per regex among {direct, 3-way, multi-way}; blare_best below takes
the per-query minimum of the three, which is the bandit's converged choice and so is
generous to BLARE.

  python3 experiments/baselines/blare_compare.py --dataset tpch
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "baselines"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json, time, math, argparse, statistics as st
HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
SS = _layout.virtual(_OLD_SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from harness_statements import build_assign_any, column_has_newline
from tsql_compat import nprefix
from relic import translate as _rt
from relic.translate import _like_lit, _sql_str
from relic.stage1_convert import Stage1Converter
from relic.stage2_optimize import Stage2Optimizer
from relic.engines import make_engine
from relic.config import engine_creds
import blare_split as B


def like_term(col, lit, anchor_start=False, anchor_end=False):
    """One LIKE from a literal run, escaped exactly as the translator escapes literals."""
    body = "".join(_like_lit(c) for c in lit)
    if not anchor_start:
        body = "%" + body
    if not anchor_end:
        body = body + "%"
    esc = " ESCAPE '\\'" if "\\" in body else ""
    return f"({col} LIKE {_sql_str(body)}{esc})"


def blare_predicate(pattern, col, mode):
    """BLARE's decomposition as a SQL predicate, or None when it extracts no literal
    (BLARE's 'direct' mode: the regex runs unaided)."""
    esc = pattern.replace("'", "''")
    if mode == "3way":
        pre, suf, a1, a2 = B.three_way(pattern)
        terms = []
        if pre:
            terms.append(like_term(col, pre, anchor_start=a1))
        if suf:
            terms.append(like_term(col, suf, anchor_end=a2))
    else:
        # per-run anchors: '^'/'$' bind a run only when nothing separates them, so
        # '^.*SS.*$' gives '%SS%' and not the whole-string equality 'SS'.
        terms = [like_term(col, t, anchor_start=a, anchor_end=b)
                 for t, a, b in B.runs_with_anchors(pattern)]
    if not terms:
        return None
    return " AND ".join(terms) + f" AND REGEXP_LIKE({col}, '{esc}')"


def warm_timed(cur, sql):
    cur.execute("SET STATISTICS XML OFF")
    cur.execute(sql)                      # warm-up, discarded
    while cur.nextset():
        pass
    return M.run_xml(cur, sql)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="tpch")
    a = ap.parse_args()
    pilot = [r for r in csv.DictReader(open(_loc(_OLD_SS, f"pilot_{a.dataset}.csv")))
             if r.get("status") == "ok"]
    inst = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{a.dataset}.csv"), encoding="utf-8"))}
    db = inst[pilot[0]["qid"]]["db"]
    con, cur = M.connect(db)
    M.ensure_indexes(cur, a.dataset, _L())
    _e, _c = engine_creds("sqlserver")
    eng = make_engine("sqlserver", _c); ec = eng.connect(db)
    s1 = Stage1Converter(min_len=1, engine="sqlserver")
    types, out, t0 = {}, [], time.time()
    print(f"{a.dataset}: {len(pilot)} patterns (same qids as the pilot), windex + warm\n", flush=True)

    for i, pr in enumerate(pilot, 1):
        qid = pr["qid"]; r = inst[qid]
        tbl, col = r["table"], r["column"]
        if (tbl, col) not in types:
            types[(tbl, col)] = M.get_coltypes(cur, tbl)
        pat = r["inst_regex"]
        oq = f"select * from {tbl} where regexp_like({col},'{pat}')"
        rec = dict(qid=qid, table=tbl, column=col, regex=pat)
        try:
            tok = _rt.set_column_newline(column_has_newline(cur, tbl, col))
            try: c = s1.convert(oq)
            finally: _rt._COL_NEWLINE.reset(tok)
            o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
            rec["relic_status"] = c.status; rec["relic_mech"] = o.mechanism
        except Exception as e:
            print(f"  [{i}] {qid} stage error {e}"); continue
        forms = {"orig": oq, "relic": o.optimized_query}
        for mode, key in (("3way", "blare3"), ("multi", "blareM")):
            p = blare_predicate(pat, col, mode)
            rec[key + "_mode"] = "direct" if p is None else mode
            forms[key] = oq if p is None else f"select * from {tbl} where {p}"
        try:
            for nm, q in forms.items():
                s = nprefix(build_assign_any(q, tbl, types[(tbl, col)], force_scan=False))
                res = warm_timed(cur, s)
                rec[nm + "_s"] = res["cold_s"]
                rec[nm + "_rows"] = res["actual_rows"]
                rec[nm + "_index"] = res["index_used"]
        except Exception as e:
            rec["error"] = str(e).split("SQL Server]")[-1][:70]
            print(f"  [{i}] {qid} EXEC ERROR {rec['error']}", flush=True)
            out.append(rec); continue
        rec["rows_agree"] = len({rec[f"{n}_rows"] for n in forms}) == 1
        out.append(rec)
        print(f"  [{i}/{len(pilot)}] {qid:12} {rec['relic_status']:8} "
              f"orig {rec['orig_s']:7.3f}  relic {rec['relic_s']:7.3f}  "
              f"blare3 {rec['blare3_s']:7.3f}({rec['blare3_mode'][:6]})  "
              f"blareM {rec['blareM_s']:7.3f}  rows_ok={rec['rows_agree']} "
              f"({time.time()-t0:.0f}s)", flush=True)
        json.dump(out, open(_loc(_OLD_HERE, f"blare_compare_{a.dataset}.json"), "w"), indent=1)
    report(out, a.dataset)


def geo(v):
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else float("nan")


def report(out, ds):
    ok = [r for r in out if r.get("rows_agree") and r.get("orig_s")]
    print(f"\n==== {ds}: {len(ok)} queries, with-index, warm ====")
    print(f"row counts agree across all four arms: {sum(1 for r in out if r.get('rows_agree'))}/{len(out)}")
    print(f"\n{'arm':10} {'geo speedup':>12} {'median':>9} {'median time':>12} {'wins':>6}")
    arms = ("relic", "blare3", "blareM")
    for nm in arms:
        sp = [r["orig_s"] / r[nm + "_s"] for r in ok]
        wins = sum(1 for r in ok if all(r[nm + "_s"] <= r[o + "_s"] for o in arms))
        print(f"{nm:10} {geo(sp):11.2f}x {st.median(sp):8.2f}x "
              f"{st.median([r[nm+'_s'] for r in ok]):11.3f}s {wins:6}")
    bb = [min(r["blare3_s"], r["blareM_s"], r["orig_s"]) for r in ok]
    sp = [r["orig_s"] / b for r, b in zip(ok, bb)]
    print(f"{'blare_best':10} {geo(sp):11.2f}x {st.median(sp):8.2f}x {st.median(bb):11.3f}s"
          f"   (per-query min: the bandit's converged choice)")
    rl = [r["orig_s"] / r["relic_s"] for r in ok]
    print(f"\nRELIC vs blare_best: RELIC faster on {sum(1 for r,b in zip(ok,bb) if r['relic_s']<b)}/{len(ok)}"
          f"; geo ratio {geo([b/r['relic_s'] for r,b in zip(ok,bb)]):.2f}x")
    for lab, sub in (("exact rewrites (no residual regex)", [r for r in ok if r["relic_status"] == "complete"]),
                     ("partial rewrites (residual regex)", [r for r in ok if r["relic_status"] == "partial"])):
        if not sub: continue
        b2 = [min(r["blare3_s"], r["blareM_s"], r["orig_s"]) for r in sub]
        print(f"\n  {lab}  n={len(sub)}")
        print(f"     relic      geo {geo([r['orig_s']/r['relic_s'] for r in sub]):6.2f}x")
        print(f"     blare_best geo {geo([r['orig_s']/b for r, b in zip(sub, b2)]):6.2f}x")
    d = sum(1 for r in ok if r["blare3_mode"] == "direct")
    print(f"\nBLARE extracted no literal (falls back to direct mode): {d}/{len(ok)}")
    idx = {nm: sum(1 for r in ok if r.get(nm + "_index") == "Yes") for nm in arms}
    print(f"used an index: {idx}")


class _L:
    def info(self, m): pass
    def warning(self, m): pass
    def error(self, m): print(m)


if __name__ == "__main__":
    main()
