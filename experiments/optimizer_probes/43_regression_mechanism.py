#!/usr/bin/env python3
"""Why the regressions gather on DSB, TPC-DS and TPC-H (the paper's paragraph on the per-dataset speedup box plot).

Offline: the gate data (experiments/gate/gate_features.py OUT: elapsed times o, w and the plan-digest features of the
stored plans) and the CPU times and degrees of parallelism of the final campaign (data/campaign,
data/campaign). A rewrite is slower if o / w < 1.
  python3 experiments/optimizer_probes/43_regression_mechanism.py   -> optimizer_probes/regression_mechanism.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass; csv.field_size_limit(sys.maxsize)
import numpy as np, pandas as pd, gate_features as G
pass
import re


def _scan(e):
    """(index, char, paren depth, inside a string literal) over a SQL expression."""
    depth, q, i, n = 0, False, 0, len(e)
    while i < n:
        ch = e[i]
        if q:
            if ch == "'" and i + 1 < n and e[i + 1] == "'":
                yield i, ch, depth, True; yield i + 1, ch, depth, True; i += 2; continue
            if ch == "'":
                q = False
            yield i, ch, depth, True
        elif ch == "'":
            q = True; yield i, ch, depth, True
        else:
            if ch == "(":
                depth += 1
            yield i, ch, depth, False
            if ch == ")":
                depth -= 1
        i += 1


def likes(e):
    """Number of LIKE predicates outside string literals (the word 'like' in a pattern is not one)."""
    return len(re.findall(r"\bLIKE\b", "".join(" " if inq else ch for _i, ch, _d, inq in _scan(e or "")), re.I))
df = pd.read_parquet(G.OUT).set_index("qid")
for ds in sorted(df.dataset.unique()):
    for r in csv.DictReader(open(_loc(_OLD_SS, "campaign_final", f"{ds}.csv"), encoding="utf-8")):
        df.loc[r["qid"], "cpu_o"] = float(r["orig_free_cpu"]); df.loc[r["qid"], "dop_o"] = float(r["orig_free_dop"])
    for r in csv.DictReader(open(_loc(_OLD_SS, "campaign_final", f"{ds}.csv"), encoding="utf-8")):
        df.loc[r["qid"], "cpu_w"] = float(r["rwW_cpu"]); df.loc[r["qid"], "dop_w"] = float(r["rwW_dop"])
sp = df.o / df.w; slow = sp < 1; three = df.dataset.isin(["dsb", "tpcds", "tpch"])
s3 = df[three & slow]; ser = s3[s3.pd_r_parallel == 0]
out = dict(slower_all=int(slow.sum()), slower_three=len(s3),
           three_orig_parallel_share=float(df[three].pd_o_parallel.mean()), other_orig_parallel_share=float(df[~three].pd_o_parallel.mean()),
           three_slower_orig_dop_median=float(s3.dop_o.median()),
           three_slower_like_est_sel_median=float(s3.pd_r_est_sel.median()),
           three_slower_serial=len(ser), three_slower_serial_less_cpu=int((ser.cpu_w < ser.cpu_o).sum()),
           three_slower_lookup_share=float(s3.pd_r_lookup.mean()),
           three_slower_cpu_ratio_median=float((s3.cpu_o / s3.cpu_w).median()), three_slower_speedup_median=float(sp[three & slow].median()),
           other_rewrite_parallel_share=float(df[~three].pd_r_parallel.mean()))
# deployed form and, for complete rewrites, the number of LIKE predicates (likes() on the deployed rewrite
# of the overhead run, which skips the word inside literals; the campaign's like_terms where that row has none)
form, nlike = {}, {}
for ds in ("dsb", "tpcds", "tpch"):
    camp = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_SS, "campaign_final", f"{ds}.csv"), encoding="utf-8"))}
    for r in csv.DictReader(open(_loc(_OLD_SS, "overhead", "uncapped", f"{ds}.csv"), encoding="utf-8")):
        c = camp[r["qid"]]; form[r["qid"]] = (c["status"], c["mechanism"])
        nlike[r["qid"]] = likes(r["rewrite"]) if r["rewrite"] else int(c["like_terms"])
d = df[three].copy(); d["status"] = [form[q][0] for q in d.index]; d["form"] = [form[q][1] for q in d.index]
d["likes"] = [nlike[q] for q in d.index]; d["slow"] = (d.o / d.w) < 1; d["serial"] = d.pd_r_parallel == 0
out["by_form"] = {f"{st}/{fm}": dict(rewrites=int(len(g)), slower=int(g.slow.sum()), slower_serial=int((g.slow & g.serial).sum()))
                  for (st, fm), g in d.groupby(["status", "form"])}
cp = d[d.status == "complete"]
B = [("1", 1, 1), ("2", 2, 2), ("3--4", 3, 4), ("5--10", 5, 10), ("11--50", 11, 50), ("51+", 51, 10 ** 9)]
out["complete_by_likes"] = [dict(bucket=b, rewrites=int(((cp.likes >= lo) & (cp.likes <= hi)).sum()),
                                 slower=int((cp.slow & (cp.likes >= lo) & (cp.likes <= hi)).sum()),
                                 slower_serial=int((cp.slow & cp.serial & (cp.likes >= lo) & (cp.likes <= hi)).sum())) for b, lo, hi in B]
out["complete_slower_median_likes"] = float(cp[cp.slow].likes.median())
json.dump(out, open(_loc(_OLD_HERE, "regression_mechanism.json"), "w"), indent=1); print(json.dumps(out, indent=1))
