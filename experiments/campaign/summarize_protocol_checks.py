#!/usr/bin/env python3
"""Summarise results_protocol/: repeatability (two warm runs in one session), drift (a later
session against the campaign cell, under the tag its campaign cells were measured with),
instrumentation (client wall-clock with SET STATISTICS XML on vs off), and the factor between
the runs tagged A and B of the same BIRD sample. Writes protocol_summary.json.
  python3 experiments/campaign/summarize_protocol_checks.py"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
import os, csv, glob, json, math, statistics as st
HERE = os.path.dirname(os.path.abspath(__file__))
HOME = {"A": {"dsb", "tpcds", "enron", "dblp", "prosite", "webpages", "tpch"}, "B": {"bird", "us_acc", "imdb"}}
F = 0.001
num = lambda x: max(float(x), F) if x not in ("", None) else None
gm = lambda xs: math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else None
rows = []
for f in sorted(glob.glob(_loc(_OLD_HERE, "results_protocol", "*.csv"))):
    rows += [r for r in csv.DictReader(open(f)) if not r.get("error")]
S = {"n": len(rows)}
rel = lambda a, b: abs(a - b) / ((a + b) / 2)
for k in ("orig", "rw"):
    v = sorted(rel(num(r[f"{k}1_s"]), num(r[f"{k}2_s"])) for r in rows)
    S[f"repeat_{k}"] = dict(median_pct=100 * st.median(v), p90_pct=100 * v[int(0.9 * len(v))], within5_pct=100 * sum(x <= .05 for x in v) / len(v))
home = [r for r in rows if r["dataset"] in HOME[r["tag"]]]
dr = [((num(r["orig1_s"]) + num(r["orig2_s"])) / 2) / num(r["campaign_orig_s"]) for r in home]
S["drift_home"] = dict(n=len(dr), geo_ratio=gm(dr), median_abs_pct=100 * st.median(abs(x - 1) for x in dr),
                       within10_pct=100 * sum(abs(x - 1) <= .10 for x in dr) / len(dr),
                       per_dataset={d: gm([x for x, r in zip(dr, home) if r["dataset"] == d]) for d in sorted({r["dataset"] for r in home})})
ins = [num(r[f"{k}_wall_xml"]) / num(r[f"{k}_wall_plain"]) for r in rows for k in ("orig", "rw")]
S["instrumentation"] = dict(n=len(ins), geo_xml_over_plain=gm(ins), median=st.median(ins))
A = {r["qid"]: r for r in rows if r["tag"] == "A" and r["dataset"] == "bird"}
B = {r["qid"]: r for r in rows if r["tag"] == "B" and r["dataset"] == "bird"}
q = sorted(set(A) & set(B))
o = lambda r, k: (num(r[f"{k}1_s"]) + num(r[f"{k}2_s"])) / 2
S["bird_A_vs_B"] = dict(n=len(q), orig_A_over_B=gm([o(A[x], "orig") / o(B[x], "orig") for x in q]),
                               rw_A_over_B=gm([o(A[x], "rw") / o(B[x], "rw") for x in q]),
                               speedup_A=gm([o(A[x], "orig") / o(A[x], "rw") for x in q]),
                               speedup_B=gm([o(B[x], "orig") / o(B[x], "rw") for x in q]))
json.dump(S, open(_loc(_OLD_HERE, "protocol_summary.json"), "w"), indent=1)
print(json.dumps(S, indent=1))
