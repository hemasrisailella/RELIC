"""Does SQL Server's estimated CPU cost of a predicate depend on the predicate? (S4.1)

Probe 01 compares four hand-written predicates on one table. This one reads every stored
plan of the workload (sqlserver/plans_v2 + plans_v3, ~50k) and, for each operator that
evaluates a REGEXP_LIKE or LIKE predicate, computes
    per-row CPU = EstimateCPU / input rows   (x DOP when the operator is parallel)
grouped by operator, predicate kind and size (LIKE terms, regex length). EstimateCPU is the
optimizer's compile-time estimate, not a measurement.

Findings (2026-11-02):
  * inside a scan, every predicate costs 1.1e-6 per row -- a regex of any length, one LIKE,
    or an OR of up to ten -- the per-row scan cost of a scan with no predicate at all;
  * in a separate Filter the model charges per comparison: a regex costs 8.8e-7 per row
    whatever its length, the same as one LIKE, while an OR of n LIKEs costs (4.8 + 4n)e-7.
Writes mssql_cpu_cost.json next to this script.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree

import sys, re, json, collections, statistics as st
import os
HERE = os.path.dirname(os.path.abspath(__file__))
pass
import xml.etree.ElementTree as ET
import relic.plan_digest as P
NS = P.NS
groups = collections.defaultdict(list)
fit = []
for key, fld, xml in P.iter_plans():
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        continue
    hw = root.find(f".//{NS}OptimizerHardwareDependentProperties")
    dop = float(hw.get("EstimatedAvailableDegreeOfParallelism")) if hw is not None and hw.get("EstimatedAvailableDegreeOfParallelism") else 1.0
    parent = {c: p for p in root.iter() for c in p}
    for rel in root.iter(f"{NS}RelOp"):
        op = rel.get("PhysicalOp")
        if op not in ("Table Scan", "Clustered Index Scan", "Index Scan", "Filter"):
            continue
        # predicates owned by THIS operator (not nested RelOps)
        own = None
        for child in rel:
            for pr in child.iter(f"{NS}Predicate"):
                # the nearest RelOp ancestor must be `rel`
                a = pr
                while a is not None and a.tag != f"{NS}RelOp":
                    a = parent.get(a)
                if a is rel:
                    so = pr.find(f".//{NS}ScalarOperator"); own = so.get("ScalarString") if so is not None else ""
                    break
            if own is not None:
                break
        if not own:
            continue
        kind = P._pred_kind(own)
        if not kind:
            continue
        cpu = float(rel.get("EstimateCPU") or "nan")
        if op == "Filter":
            kids = [c for c in rel.iter(f"{NS}RelOp") if c is not rel]
            rows = float(kids[0].get("EstimateRows")) if kids else float("nan")
        else:
            rows = float(rel.get("EstimatedRowsRead") or rel.get("TableCardinality") or "nan")
        if not rows or rows != rows or rows < 1000:
            continue
        par = rel.get("Parallel") == "1"
        per_row = cpu * (dop if par else 1.0) / rows
        n_like = len(re.findall(r"\blike\b", own, flags=re.I))
        m = re.search(r"regexp_like\([^,]+,N'((?:[^']|'')*)'", own)
        rlen = len(m.group(1)) if m else 0
        size = ("1 LIKE" if n_like == 1 else "2-10" if n_like <= 10 else "11-100" if n_like <= 100
                else "101-1000" if n_like <= 1000 else ">1000") if n_like else \
               ("regex len<=10" if rlen <= 10 else "regex len 11-40" if rlen <= 40 else "regex len>40")
        groups[(op, kind, size)].append(per_row)
        if op == "Filter" and kind == "like":
            fit.append((n_like, per_row, own.count(' OR '), own.count(' AND '), 'CASE' in own.upper()))
print(f"{'operator':<22} {'predicate':<10} {'size':<16} {'n':>6}  per-row EstimateCPU (x1e-7): median  p5 .. p95")
for k in sorted(groups):
    v = sorted(groups[k]);
    if len(v) < 20: continue
    q = lambda p: v[int(p * (len(v) - 1))] * 1e7
    print(f"{k[0]:<22} {k[1]:<10} {k[2]:<16} {len(v):>6}  {q(.5):8.3f}  {q(.05):6.3f} .. {q(.95):6.3f}")

# exact per-term model for a plain OR of n >= 2 LIKEs in a Filter (no AND / CASE):
#   per_row = (2.8 + 7.0 n) x 1e-7
import numpy as np
pure = [(n, pr) for n, pr, o, a_, c in fit if a_ == 0 and o == n - 1 and n >= 2 and not c]
x = np.array([q[0] for q in pure], float); y = np.array([q[1] for q in pure])
rel = np.abs(y - (2.8e-7 + 7.0e-7 * x)) / y
exact = float(np.mean(rel < 0.001))
print(f"\nFilter, plain OR of n LIKEs: per-row = (2.8 + 7.0 n)e-7 exact for {100*exact:.2f}% of {len(x):,} "
      f"(n = 2..{int(x.max())})")
i500 = int(np.argmin(np.abs(x - 500)))
med = lambda k: float(np.median(groups[k])) if groups.get(k) else None
out = {"plans_operators": sum(len(v) for v in groups.values()),
       "scan_regex_per_row": [med(("Table Scan", "regex", s)) for s in ("regex len<=10", "regex len 11-40", "regex len>40")],
       "scan_like_per_row": [med(("Table Scan", "like", s)) for s in ("1 LIKE", "2-10")],
       "filter_regex_per_row": [med(("Filter", "regex", s)) for s in ("regex len<=10", "regex len 11-40", "regex len>40")],
       "filter_one_like_per_row": med(("Filter", "like", "1 LIKE")),
       "filter_or_model": "(2.8 + 7.0 n) x 1e-7 per row",
       "filter_or_exact_share": exact, "filter_or_n": len(x), "max_like_terms": int(x.max()),
       "or_near500_terms": int(x[i500]), "or_near500_ratio_to_one_like": float(y[i500] / 8.8e-7),
       "or_max_ratio_to_one_like": float(y[int(np.argmax(x))] / 8.8e-7)}
json.dump(out, open(_loc(_OLD_HERE, "mssql_cpu_cost.json"), "w"), indent=1)
print(json.dumps(out, indent=1))
