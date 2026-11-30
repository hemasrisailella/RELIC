#!/usr/bin/env python3
"""Compare the plan snapshots taken before and after the full-scan statistics update.

Per query: did Stage 2 deploy a different rewrite (form or text), did the original's or the rewrite's
plan change shape (operators, parallelism, index used), or did only the estimates move? A query whose
plan shape and deployed rewrite are both unchanged runs the same plan, so its measured times stand;
the rest need re-timing. Also: how close the complete rewrites' LIKE estimates are to the actual row
count before and after.
  python3 experiments/optimizer_probes/41c_compare_stats_fullscan.py
    -> stats_fullscan/compare.json, stats_fullscan/retime_qids.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json, math, collections
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE)
csv.field_size_limit(sys.maxsize)
D = _loc(_OLD_HERE, "stats_fullscan")
load = lambda ph, ds: {r["qid"]: r for r in map(json.loads, open(os.path.join(D, ph, f"{ds}.jsonl")))}
dsets = sorted(f[:-6] for f in os.listdir(os.path.join(D, "after")) if f.endswith(".jsonl"))
res, retime = {}, {"orig": [], "rewrite": []}
for ds in dsets:
    B, A = load("before", ds), load("after", ds)
    camp = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_SS, "campaign_final", f"{ds}.csv"), encoding="utf-8"))}
    n = collections.Counter(); err_b, err_a = [], []
    for q, b in B.items():
        a = A.get(q)
        if a is None or "error" in a or "error" in b:
            n["error or missing"] += 1; continue
        n["queries"] += 1
        if b["status"] != a["status"]: n["Stage 1 verdict changed"] += 1
        if b["orig"]["sig"] != a["orig"]["sig"]: n["original plan shape changed"] += 1; retime["orig"].append(q)
        if b["orig"]["rows"] != a["orig"]["rows"]: n["original estimate changed"] += 1
        if "rw" in b:
            form = b.get("mechanism") != a.get("mechanism") or b.get("rw_sha") != a.get("rw_sha")
            shape = b["rw"]["sig"] != a["rw"]["sig"]
            if form: n["deployed rewrite changed"] += 1
            if shape: n["rewrite plan shape changed"] += 1
            if form or shape: retime["rewrite"].append(q)
            elif b["rw"]["rows"] != a["rw"]["rows"]: n["rewrite: only the estimate moved"] += 1
            if b["status"] == "complete" and camp.get(q, {}).get("orig_rows", "") not in ("", None):
                act = max(float(camp[q]["orig_rows"]), 1.0)
                err_b.append(abs(math.log10(max(b["rw"]["rows"], 1) / act))); err_a.append(abs(math.log10(max(a["rw"]["rows"], 1) / act)))
    med = lambda v: sorted(v)[len(v) // 2] if v else None
    n["complete rewrites: median |log10(LIKE estimate / actual)| before"] = med(err_b)
    n["complete rewrites: median |log10(LIKE estimate / actual)| after"] = med(err_a)
    n["complete rewrites: estimate closer after / farther / same"] = (sum(x < y for x, y in zip(err_a, err_b)), sum(x > y for x, y in zip(err_a, err_b)), sum(x == y for x, y in zip(err_a, err_b)))
    res[ds] = dict(n)
json.dump(res, open(os.path.join(D, "compare.json"), "w"), indent=1)
json.dump({k: sorted(set(v)) for k, v in retime.items()}, open(os.path.join(D, "retime_qids.json"), "w"), indent=1)
for ds, r in res.items():
    print(f"\n{ds}"); [print(f"  {k}: {v}") for k, v in r.items()]
print(f"\nre-time: {len(set(retime['orig']))} originals, {len(set(retime['rewrite']))} rewrites  -> stats_fullscan/retime_qids.json")
