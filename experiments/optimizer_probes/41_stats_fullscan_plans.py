#!/usr/bin/env python3
"""Plan snapshot for the full-scan statistics change: compile-only (SET SHOWPLAN_XML), nothing executed.

For every query of the given datasets, run Stage 1 and Stage 2 exactly as experiments/overhead/measure_stages.py
does (Stage 2's form choice depends on compiled estimates, so it is redone), compile the original and the
deployed rewrite as the campaign submits them (build_assign_any + nprefix), and record per plan:
  sig   the plan's shape: every RelOp in document order as PhysicalOp/parallel flag/index used
  rows  the statement's estimated rows;  cost  its estimated subtree cost;  mem  desired memory (KB)
plus Stage 2's mechanism, the rewrite's LIKE count and a hash of the rewrite text.

Run once before and once after optimizer_probes/41b_update_stats_fullscan.py, then compare with
41c_compare_stats_fullscan.py.
  python3 experiments/optimizer_probes/41_stats_fullscan_plans.py --phase before
  python3 experiments/optimizer_probes/41_stats_fullscan_plans.py --phase after
  (--limit N: smoke run into stats_fullscan/smoke_<phase>/)"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json, time, argparse, hashlib, re
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE)
pass
import measure_stages as OS                       # sets sys.path and imports the pipeline (main() not run)
import xml.etree.ElementTree as ET
M, RC, G, _rt = OS.M, OS.RC, OS.G, OS._rt
NS = "{http://schemas.microsoft.com/sqlserver/2004/07/showplan}"
DATASETS = ["tpcds", "bird", "prosite", "webpages", "dblp", "enron", "imdb", "us_acc"]   # every column with a sampled statistic
csv.field_size_limit(sys.maxsize)


def summarize(xml):
    x = ET.fromstring(xml); st = x.find(f".//{NS}StmtSimple"); qp = st.find(f"{NS}QueryPlan")
    sig = []
    for op in st.iter(f"{NS}RelOp"):
        obj = op.find(f"./*/{NS}Object")
        idx = obj.get("Index", "") if obj is not None else ""
        sig.append(f"{op.get('PhysicalOp')}{'*' if op.get('Parallel') in ('1', 'true') else ''}{'[' + idx + ']' if idx else ''}")
    mg = qp.find(f"{NS}MemoryGrantInfo")
    return dict(sig="|".join(sig), rows=float(st.get("StatementEstRows")), cost=float(st.get("StatementSubTreeCost")),
                mem=int(mg.get("SerialDesiredMemory")) if mg is not None else 0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", required=True, choices=["before", "after"])
    ap.add_argument("--datasets", default=",".join(DATASETS))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default="", help="output directory (default stats_fullscan/<phase>)")
    a = ap.parse_args()
    out = a.out or _loc(_OLD_HERE, "stats_fullscan", (f"smoke_{a.phase}" if a.limit else a.phase)); os.makedirs(out, exist_ok=True)
    for ds in a.datasets.split(","):
        camp = list(csv.DictReader(open(_loc(_OLD_SS, "campaign_final", f"{ds}.csv"), encoding="utf-8")))
        if a.limit: camp = camp[:a.limit]
        path = os.path.join(out, f"{ds}.jsonl")
        done = {json.loads(l)["qid"] for l in open(path)} if os.path.exists(path) else set()
        todo = [r for r in camp if r["qid"] not in done]
        if not todo:
            print(f"{ds}: already complete ({len(done)})", flush=True); continue
        force = ds not in RC.INDEXED
        con, cur = M.connect(G.DB[ds])
        _e, _c = OS.engine_creds("sqlserver"); eng = OS.make_engine("sqlserver", _c); ec = eng.connect(G.DB[ds])
        s1 = OS.Stage1Converter(min_len=1, engine="sqlserver")
        ntok = _rt.set_column_newline(True); etok = _rt._ENGINE.set("sqlserver")
        types, t0 = {}, time.time()
        try:
            with open(path, "a", encoding="utf-8") as fh:
                for i, r in enumerate(todo, 1):
                    tbl, col, pat = r["table"], r["column"], r["inst_regex"]
                    if tbl not in types: types[tbl] = M.get_coltypes(cur, tbl)
                    oq = f"select * from {tbl} where regexp_like({col},N'{pat.replace(chr(39), chr(39) * 2)}')"
                    rec = dict(qid=r["qid"], dataset=ds)
                    try:
                        c = s1.convert(oq); rec["status"] = c.status
                        _rt._ENGINE.set("sqlserver")
                        rec["orig"] = summarize(OS.showplan(cur, OS.nprefix(OS.build_assign_any(oq, tbl, types[tbl], force))))
                        if c.status in ("complete", "partial"):
                            o = OS.Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
                            _rt._ENGINE.set("sqlserver")
                            rec.update(mechanism=o.mechanism, like_terms=len(re.findall(r"\bLIKE\b", o.optimized_query, re.I)),
                                       rw_sha=hashlib.sha1(o.optimized_query.encode()).hexdigest()[:16])
                            rec["rw"] = summarize(OS.showplan(cur, OS.nprefix(OS.build_assign_any(o.optimized_query, tbl, types[tbl], force))))
                    except Exception as e:
                        rec["error"] = (type(e).__name__ + ": " + str(e))[:200]
                    fh.write(json.dumps(rec) + "\n"); fh.flush()
                    if i % 100 == 0 or a.limit:
                        print(f"  {ds} {i}/{len(todo)} {r['qid']} {time.time() - t0:.0f}s {rec.get('error', '')}"[:200], flush=True)
        finally:
            _rt._COL_NEWLINE.reset(ntok); _rt._ENGINE.reset(etok); con.close()
        print(f"{ds}: {len(todo)} queries in {time.time() - t0:.0f}s", flush=True)
    print(f"PHASE {a.phase.upper()} DONE", flush=True)


if __name__ == "__main__":
    main()
