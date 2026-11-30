#!/usr/bin/env python3
"""Workload-wide: how close is the optimizer's row estimate to the truth for the original
REGEXP query and for its complete LIKE rewrite (no regex left in it)? Offline: reads
StatementEstRows from the stored plans of results_final (orig_free, rw_free) and the true
row count (orig_rows; every rewrite returns the same rows). q-error = max(e,a)/min(e,a),
both floored at 1 row. Writes workload_like_qerror.json.  python3 experiments/optimizer_probes/37_workload_like_qerror.py"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json, glob, re, statistics as st
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE)
csv.field_size_limit(sys.maxsize)
sizes = {(t["dataset"], t["table"]): t["rows"] for t in json.load(open(_loc(_OLD_HERE, "mssql_table_sizes.json")))}
meta = {}
for f in glob.glob(_loc(_OLD_SS, "campaign_final", "*.csv")):
    for r in csv.DictReader(open(f, encoding="utf-8")):
        meta[r["qid"]] = r
ER = re.compile(r'<StmtSimple [^>]*?StatementEstRows="([\d.eE+-]+)"')


def q(e, a):
    e, a = max(e, 1.0), max(a, 1.0); return max(e, a) / min(e, a)


recs = []
for f in glob.glob(_loc(_OLD_SS, "campaign_final", "plans", "*.jsonl")):
    for line in open(f, encoding="utf-8"):
        d = json.loads(line); r = meta[d["qid"]]; p = d["plans"]
        if r["status"] != "complete" or "orig_free" not in p or "rw_free" not in p:
            continue
        eo, er = ER.search(p["orig_free"]), ER.search(p["rw_free"])
        if not (eo and er):
            continue
        n = sizes[(r["dataset"], r["table"])]; a = int(r["orig_rows"])
        recs.append(dict(qid=d["qid"], true_pct=100 * a / n, regex_est_pct=100 * float(eo.group(1)) / n,
                         like_est_pct=100 * float(er.group(1)) / n,
                         q_regex=q(float(eo.group(1)), a), q_like=q(float(er.group(1)), a)))
BINS = [(-1, 0, "0 (no match)"), (0, 1, "(0, 1%]"), (1, 10, "(1, 10%]"), (10, 50, "(10, 50%]"), (50, 100, "(50, 100%]")]
out = dict(n=len(recs), bins=[])
gm = lambda v: st.geometric_mean(v)
print(f"{'true match':14} {'n':>5}  {'REGEXP est':>11} {'LIKE est (median)':>18}  {'q REGEXP':>9} {'q LIKE':>7}  LIKE within 2x")
for lo, hi, lab in BINS:
    s = [x for x in recs if (x["true_pct"] == 0 if hi == 0 else lo < x["true_pct"] <= hi)]
    if not s: continue
    b = dict(bin=lab, n=len(s), regex_est_pct=sorted({round(x["regex_est_pct"], 3) for x in s}),
             like_est_pct_median=st.median(x["like_est_pct"] for x in s),
             true_pct_median=st.median(x["true_pct"] for x in s),
             q_regex_gm=gm([x["q_regex"] for x in s]), q_like_gm=gm([x["q_like"] for x in s]),
             like_within2=sum(x["q_like"] <= 2 for x in s), like_better=sum(x["q_like"] < x["q_regex"] for x in s))
    out["bins"].append(b)
    print(f"{lab:14} {b['n']:5}  {str(b['regex_est_pct']):>11} {b['like_est_pct_median']:17.3f}%  {b['q_regex_gm']:9.1f} {b['q_like_gm']:7.1f}  {b['like_within2']}/{b['n']}")
nz = [x for x in recs if x["true_pct"] > 0]
out["matching"] = dict(n=len(nz), q_regex_gm=gm([x["q_regex"] for x in nz]), q_like_gm=gm([x["q_like"] for x in nz]),
                       like_better=sum(x["q_like"] < x["q_regex"] for x in nz))
out["all"] = dict(q_regex_gm=gm([x["q_regex"] for x in recs]), q_like_gm=gm([x["q_like"] for x in recs]),
                  like_better=sum(x["q_like"] < x["q_regex"] for x in recs))
print("queries that match:", out["matching"]); print("all:", out["all"])
json.dump(out, open(_loc(_OLD_HERE, "workload_like_qerror.json"), "w"), indent=1)
