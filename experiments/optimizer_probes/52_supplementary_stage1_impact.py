#!/usr/bin/env python3
"""Stage 1 on the 10,000 queries with no column declared (must reproduce the overhead run exactly) and with the two columns
that hold characters outside the BMP declared (Stage1Converter(supplementary=...)): which rewrites the rule changes.
  python3 experiments/optimizer_probes/52_supplementary_stage1_impact.py
  -> data/probes/supplementary_stage1_regression.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import sys, csv, glob
pass; csv.field_size_limit(sys.maxsize)
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
SUP = {("pages", "content"), ("name_basics", "primaryname")}
U = {r["qid"]: r for f in glob.glob(_loc("sqlserver/overhead/uncapped", "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}
camp = {r["qid"]: r for f in glob.glob(_loc("sqlserver/campaign_final", "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}
res = {}
for label, sup in (("off", None), ("on", SUP)):
    s1 = Stage1Converter(min_len=1, engine="sqlserver", supplementary=sup); _rt.set_column_newline(True); _rt._ENGINE.set("sqlserver")
    diff, changed = 0, []
    for q, r in U.items():
        c = camp[q]; oq = f"select * from {c['table']} where regexp_like({c['column']},N'{c['inst_regex'].replace(chr(39), chr(39) * 2)}')"
        out = s1.convert(oq); s = out.naive_query or ""
        if s != r["s1_query"] or out.status != r["status"]:
            diff += 1; changed.append((q, r["status"], out.status))
    res[label] = changed
    print(f"flag {label}: {diff} of {len(U)} Stage 1 outputs differ from the overhead run")
import collections, json
ch = res["on"]
print("with the flag on for the two columns:", collections.Counter((q.split('_')[0], a, b) for q, a, b in ch))
json.dump(dict(off=res["off"], on=res["on"]), open(_loc("sqlserver/optimizer_probes", "supplementary_stage1_regression.json"), "w"), indent=1)
