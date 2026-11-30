#!/usr/bin/env python3
"""Time the three forcing forms: plain / CASE (ours) / guarded (probe 19's form).

Companion to 19_guarded_prefilter.py, which showed the three compile to the same access
path. This executes them -- 3 forms x {windex, woindex} x {cold, warm} per query -- and
checks row counts agree, so the proposal is evaluated on runtime, not only on plan shape.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, re, json, argparse, math, statistics as st
HERE = os.path.dirname(os.path.abspath(__file__))
SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from harness_statements import build_assign_any, column_has_newline
from tsql_compat import nprefix, unsupported_reason
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
from relic.stage2_optimize import Stage2Optimizer
from relic.engines import make_engine
from relic.config import engine_creds
pass
from importlib import import_module
G = import_module("19_guarded_prefilter")


def timed(cur, sql, cache):
    if cache == "cold":
        M.cold(cur); return M.run_xml(cur, sql)
    cur.execute("SET STATISTICS XML OFF"); cur.execute(sql)
    while cur.nextset(): pass
    return M.run_xml(cur, sql)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="enron"); ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--scan", type=int, default=400)
    a = ap.parse_args()
    rows = [r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{a.dataset}.csv"), encoding="utf-8"))
        if not unsupported_reason(r["inst_regex"])][:a.scan]
    db = rows[0]["db"]; con, cur = M.connect(db)
    M.ensure_indexes(cur, a.dataset, G._L())
    _e, _c = engine_creds("sqlserver"); eng = make_engine("sqlserver", _c); ec = eng.connect(db)
    s1 = Stage1Converter(min_len=1, engine="sqlserver")
    types, out = {}, []
    for r in rows:
        if len(out) >= a.n: break
        tbl, col = r["table"], r["column"]
        if (tbl, col) not in types: types[(tbl, col)] = M.get_coltypes(cur, tbl)
        oq = f"select * from {tbl} where regexp_like({col},N'{r['inst_regex']}')"
        try:
            tok = _rt.set_column_newline(column_has_newline(cur, tbl, col))
            try: c = s1.convert(oq)
            finally: _rt._COL_NEWLINE.reset(tok)
            if not c.translatable: continue
            o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
        except Exception: continue
        if o.mechanism != "case": continue
        pf, rx = G.split_case(o.optimized_query.split(" WHERE ", 1)[-1])
        if not pf: continue
        forms = {"orig":  oq,
                 "plain": f"SELECT * FROM {tbl} WHERE ({pf}) AND ({rx})",
                 "case":  o.optimized_query,
                 "guard": f"SELECT * FROM {tbl} WHERE {G.guarded(pf, rx)}"}
        rec = dict(qid=r["qid"], table=tbl, column=col)
        try:
            for nm, q in forms.items():
                for rg, force in (("windex", False), ("woindex", True)):
                    s = nprefix(build_assign_any(q, tbl, types[(tbl, col)], force_scan=force))
                    for cache in ("cold", "warm"):
                        res = timed(cur, s, cache)
                        rec[f"{nm}_{rg}_{cache}"] = res["cold_s"]
                        if cache == "cold": rec[f"{nm}_rows"] = res["actual_rows"]
        except Exception as e:
            print(f"  {r['qid']} exec error {str(e)[:70]}", flush=True); continue
        rec["rows_agree"] = len({rec[f"{n}_rows"] for n in forms}) == 1
        out.append(rec)
        print(f"  [{len(out)}/{a.n}] {rec['qid']:12} rows_agree={rec['rows_agree']} "
              f"case {rec['case_windex_cold']:6.2f}s  guard {rec['guard_windex_cold']:6.2f}s  "
              f"plain {rec['plain_windex_cold']:6.2f}s", flush=True)
        json.dump(out, open(_loc(_OLD_HERE, f"mssql_guarded_timed_{a.dataset}.json"), "w"), indent=1)

    print(f"\n==== {a.dataset}: {len(out)} queries ====")
    print(f"row counts agree across all four forms: {sum(1 for r in out if r['rows_agree'])}/{len(out)}")
    def geo(v): return math.exp(sum(math.log(x) for x in v)/len(v)) if v else float('nan')
    for rg in ("windex", "woindex"):
        for cache in ("cold", "warm"):
            print(f"\n-- {rg} {cache} (speedup over the unrewritten original) --")
            for nm in ("plain", "case", "guard"):
                v = [r[f"orig_{rg}_{cache}"]/r[f"{nm}_{rg}_{cache}"] for r in out
                     if r.get(f"{nm}_{rg}_{cache}")]
                t = [r[f"{nm}_{rg}_{cache}"] for r in out]
                print(f"   {nm:6} geo {geo(v):7.2f}x  median {st.median(v):7.2f}x  "
                      f"median time {st.median(t):7.3f}s")
            w = sum(1 for r in out if r[f"case_{rg}_{cache}"] < r[f"guard_{rg}_{cache}"])
            print(f"   CASE beats guard on {w}/{len(out)}")


if __name__ == "__main__":
    main()
