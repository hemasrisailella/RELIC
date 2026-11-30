#!/usr/bin/env python3
"""Does duplicating the prefilter as a plain conjunct restore SARGability?

One objection to Stage 2 is that `CASE WHEN <pf> THEN (CASE WHEN <regex> THEN 1 END) END = 1`
hides the prefilter from cardinality estimation and makes it non-SARGable; the alternative is

    <pf> AND CASE WHEN <pf> THEN (CASE WHEN <regex> THEN 1 END) END = 1

which keeps a plain conjunct the optimizer can estimate and seek on while still guarding the
regex. This compiles four forms per query -- SHOWPLAN only, nothing executed -- and reports
the access path, the estimate, and where the residual sits relative to the Gather exchange.

  python3 experiments/optimizer_probes/19_guarded_prefilter.py --dataset enron --n 200
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, re, json, argparse, collections, xml.etree.ElementTree as ET
HERE = os.path.dirname(os.path.abspath(__file__))
SS = os.path.dirname(HERE)
PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
NS = '{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
import harness as M
from harness_statements import build_assign_any, column_has_newline
from tsql_compat import nprefix, unsupported_reason
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
from relic.stage2_optimize import Stage2Optimizer
from relic.reorder import force_case_where
from relic.engines import make_engine
from relic.config import engine_creds

CASE_RE = re.compile(r"^\s*CASE WHEN \((.*)\) THEN \(CASE WHEN \((.*)\) THEN 1 ELSE 0 END\)"
                     r" ELSE 0 END = 1\s*$", re.S)


def split_case(where):
    m = CASE_RE.match(where)
    return (m.group(1), m.group(2)) if m else (None, None)


def guarded(pf, rx):
    """The guarded form: plain conjunct kept, regex still guarded."""
    return f"({pf}) AND CASE WHEN ({pf}) THEN (CASE WHEN ({rx}) THEN 1 END) END = 1"


def analyse(cur, sql):
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); x = cur.fetchone()[0]
        while cur.nextset():
            try: x = cur.fetchone()[0]
            except Exception: pass
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    t = ET.fromstring(x)
    st = t.find(f".//{NS}StmtSimple")
    ops = [(o.get("PhysicalOp"), o.get("Parallel")) for o in t.iter(f"{NS}RelOp")]
    names = [o for o, _ in ops]
    # where does the residual regex live, relative to the Gather exchange?
    resid_par = None
    for ro in t.iter(f"{NS}RelOp"):
        blob = ET.tostring(ro, encoding="unicode")
        if "regexp_like" in blob.lower() and ro.get("PhysicalOp") in ("Filter", "Compute Scalar",
                                                                     "Table Scan", "Index Scan",
                                                                     "Clustered Index Scan"):
            resid_par = (ro.get("Parallel") == "1")
            break
    return dict(seek=any("Seek" in (o or "") for o in names),
                index_scan=any(o == "Index Scan" for o in names),
                index=next((o.get("Index") for o in t.iter(f"{NS}Object")
                            if (o.get("Index") or "").startswith("[ix_")), None),
                parallel=any(o == "Parallelism" for o in names),
                est_rows=float(st.get("StatementEstRows")),
                cost=float(st.get("StatementSubTreeCost")),
                residual_parallel=resid_par, ops=" -> ".join(n for n in names[:5]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="enron")
    ap.add_argument("--n", type=int, default=200)
    a = ap.parse_args()
    # The population is the deployed one: the queries for which Stage 2 emitted CASE in the
    # merged campaign (results_final), not the first n of the library -- under the final
    # converter only 4 of enron's first 200 are CASE rewrites, against 166 in all.
    ap_res = os.environ.get("RELIC_RESULTS", _loc(_OLD_PROJ, "sqlserver", "campaign_final"))
    deployed_case = {r["qid"] for r in csv.DictReader(open(os.path.join(ap_res, f"{a.dataset}.csv"), encoding="utf-8"))
                     if r["status"] == "partial" and r["mechanism"] == "case"}
    rows = [r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{a.dataset}.csv"), encoding="utf-8"))
        if not unsupported_reason(r["inst_regex"]) and r["qid"] in deployed_case][:a.n]
    db = rows[0]["db"]
    con, cur = M.connect(db)
    M.ensure_indexes(cur, a.dataset, _L())
    _e, _c = engine_creds("sqlserver")
    eng = make_engine("sqlserver", _c); ec = eng.connect(db)
    s1 = Stage1Converter(min_len=1, engine="sqlserver")
    types, out = {}, []
    for i, r in enumerate(rows, 1):
        tbl, col = r["table"], r["column"]
        if (tbl, col) not in types:
            types[(tbl, col)] = M.get_coltypes(cur, tbl)
        oq = f"select * from {tbl} where regexp_like({col},N'{r['inst_regex']}')"
        try:
            tok = _rt.set_column_newline(True)            # the deployed (sound) rule
            try: c = s1.convert(oq)
            finally: _rt._COL_NEWLINE.reset(tok)
            if not c.translatable: continue
            o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
        except Exception:
            continue
        if o.mechanism != "case":
            continue
        pf, rx = split_case(o.optimized_query.split(" WHERE ", 1)[-1])
        if not pf:
            continue
        forms = {"plain":  f"SELECT * FROM {tbl} WHERE ({pf}) AND ({rx})",
                 "case":   o.optimized_query,
                 "guard":  f"SELECT * FROM {tbl} WHERE {guarded(pf, rx)}"}
        rec = dict(qid=r["qid"], table=tbl, column=col, regex=r["inst_regex"])
        try:
            for nm, q in forms.items():
                for rg, force in (("windex", False), ("woindex", True)):
                    rec[f"{nm}_{rg}"] = analyse(cur, nprefix(
                        build_assign_any(q, tbl, types[(tbl, col)], force_scan=force)))
        except Exception as e:
            print(f"  [{i}] {r['qid']} plan error {str(e)[:80]}"); continue
        out.append(rec)
        if len(out) % 25 == 0: print(f"  {len(out)} compiled ...", flush=True)
    json.dump(out, open(_loc(_OLD_HERE, f"mssql_guarded_{a.dataset}.json"), "w"), indent=1)
    report(out, a.dataset)


def report(out, ds):
    print(f"\n==== {ds}: {len(out)} CASE-mechanism queries, each compiled in 3 forms ====\n")
    for rg in ("windex", "woindex"):
        print(f"--- {rg} ---")
        print(f"{'form':8} {'seek':>5} {'idxscan':>8} {'tabscan':>8} {'residual below exch':>20} {'median est':>12} {'median cost':>12}")
        for nm in ("plain", "case", "guard"):
            v = [r[f"{nm}_{rg}"] for r in out]
            import statistics as st
            print(f"{nm:8} {sum(1 for x in v if x['seek']):5} "
                  f"{sum(1 for x in v if x['index_scan']):8} "
                  f"{sum(1 for x in v if not x['seek'] and not x['index_scan']):8} "
                  f"{sum(1 for x in v if x['residual_parallel']):20} "
                  f"{st.median([x['est_rows'] for x in v]):12,.0f} "
                  f"{st.median([x['cost'] for x in v]):12.2f}")
        print()
    # does guard differ from case at all?
    same = sum(1 for r in out if r["guard_windex"]["ops"] == r["case_windex"]["ops"]
               and abs(r["guard_windex"]["cost"] - r["case_windex"]["cost"]) < 1e-6)
    print(f"guard and case compile to an IDENTICAL plan+cost (windex): {same}/{len(out)}")
    same2 = sum(1 for r in out if r["guard_windex"]["ops"] == r["plain_windex"]["ops"]
                and abs(r["guard_windex"]["cost"] - r["plain_windex"]["cost"]) < 1e-6)
    print(f"guard and plain compile to an IDENTICAL plan+cost (windex): {same2}/{len(out)}")


class _L:
    def info(self, m): pass
    def warning(self, m): pass
    def error(self, m): print(m)


if __name__ == "__main__":
    main()
