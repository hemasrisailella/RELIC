#!/usr/bin/env python3
"""What the sampled-selectivity feature costs in Stage 3, query by query, and the overhead without it.

The feature runs the query's regular expression (RE2, as in overhead_stages.features) over the column's
5,000 sampled values. The overhead run drew its samples afresh and did not keep them, so this times the
same work on the gate's own samples of the same columns (data/gate/column_samples, 5,000 random non-null
values each, cut to 4,000 characters): RE2 compile plus search, one query at a time, one thread. The
overhead without the feature is the measured s3_features_s minus this time (floored at 0), every other
stage as measured.

  python3 experiments/overhead/time_sampled_selectivity.py   -> data/overhead/selectivity_cost.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, glob, json, time, statistics as st
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(sys.maxsize)
import re2, gate_features as G

U = {r["qid"]: r for f in glob.glob(_loc(_OLD_HERE, "overhead", "uncapped", "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}
camp = {r["qid"]: r for f in glob.glob(_loc(_OLD_HERE, "campaign_final", "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}
assert len(U) == 10000 and set(U) <= set(camp)
samples = {}
rows, t_start = [], time.time()
for i, q in enumerate(sorted(U), 1):
    r = camp[q]; key = (r["dataset"], r["table"], r["column"])
    if key not in samples:
        samples[key] = [(x or "")[:G.MAXLEN] for x in G.sample_column(*key)]
    s = samples[key]
    t0 = time.perf_counter()
    try:
        cre = re2.compile(r["inst_regex"]); m = sum(1 for x in s if cre.search(x))
    except Exception:
        m = None
    dt = time.perf_counter() - t0
    feat = float(U[q]["s3_features_s"] or 0)
    rows.append(dict(qid=q, dataset=r["dataset"], selectivity_s=dt, features_s=feat, features_without_s=max(feat - dt, 0.0), matches=m))
    if i % 1000 == 0:
        print(f"  {i}/{len(U)}  ({time.time() - t_start:.0f}s)", flush=True)


def dist(v):
    v = sorted(v); n = len(v); q = lambda p: v[min(n - 1, int(round(p * (n - 1))))]
    return dict(median=q(0.5), p95=q(0.95), p99=q(0.99), max=v[-1], total=sum(v))


json.dump(dict(n=len(rows), selectivity=dist([x["selectivity_s"] for x in rows]), features=dist([x["features_s"] for x in rows]),
               features_without=dist([x["features_without_s"] for x in rows]), rows=rows),
          open(_loc(_OLD_HERE, "overhead", "selectivity_cost.json"), "w"))
for k in ("selectivity_s", "features_s", "features_without_s"):
    d = dist([x[k] for x in rows]); print(f"{k:20} median {d['median']*1000:7.1f} ms  p95 {d['p95']*1000:7.1f}  p99 {d['p99']*1000:7.1f}  max {d['max']*1000:9.1f}  total {d['total']:7.1f} s")
