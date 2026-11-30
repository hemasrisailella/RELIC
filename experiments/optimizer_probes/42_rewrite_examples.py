#!/usr/bin/env python3
"""Sample complete and partial rewrites for the paper's workload section (tab:examples).

Six workload queries whose pattern runs verbatim from a real source, three rewritten completely and
three partially. For each: the library's source, the column, the pattern, and Stage 1's rewrite --
recomputed here with the converter and checked against the rewrite the overhead run recorded
(overhead/uncapped/<ds>.csv, s1_query). The paper prints the WHERE clause without the N prefixes and
without a redundant outer pair of parentheses around a single prefilter.
  python3 experiments/optimizer_probes/42_rewrite_examples.py   -> optimizer_probes/rewrite_examples.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json, re
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
QIDS = ["prosite_0044", "enron_1063", "dblp_0447", "webpages_0454", "us_acc_0242", "dblp_0342"]
lib = {r["pattern_id"]: r for r in csv.DictReader(open(_loc(_OLD_PROJ, "pattern_library", "pattern_library_v2.csv"), encoding="utf-8"))}
s1 = Stage1Converter(min_len=1, engine="sqlserver"); _rt.set_column_newline(True); _rt._ENGINE.set("sqlserver")


def printed(where):
    w = where.replace("N'", "'")
    m = re.match(r"^\(\((.*)\)\) AND (REGEXP_LIKE\(.*\))$", w, re.S)        # ((single prefilter)) AND R
    if m and not re.search(r"\)\s*(OR|AND)\s*\(", m.group(1)):
        w = f"({m.group(1)}) AND {m.group(2)}"
    return w


out = []
for q in QIDS:
    ds = q.rsplit("_", 1)[0]
    camp = next(r for r in csv.DictReader(open(_loc(_OLD_SS, "campaign_final", f"{ds}.csv"), encoding="utf-8")) if r["qid"] == q)
    ovh = next(r for r in csv.DictReader(open(_loc(_OLD_SS, "overhead", "uncapped", f"{ds}.csv"), encoding="utf-8")) if r["qid"] == q)
    L = lib[camp["pattern_id"]]; rx = camp["inst_regex"]
    assert L["regex"] == rx, (q, "not verbatim")
    c = s1.convert(f"select * from {camp['table']} where regexp_like({camp['column']},N'{rx.replace(chr(39), chr(39) * 2)}')"); _rt._ENGINE.set("sqlserver")
    assert c.status == ovh["status"] and c.naive_query == ovh["s1_query"], (q, c.status, c.naive_query, ovh["s1_query"])
    where = c.naive_query.split(" where ", 1)[1]
    out.append(dict(qid=q, source=L["source"], src_dataset=L["src_dataset"], table=camp["table"], column=camp["column"],
                    pattern=rx, status=c.status, where=where, printed=printed(where), rows=int(camp["orig_rows"])))
    print(f"{q:13} {L['source']:15} {L['src_dataset']:9} {c.status:8} {rx!r:32} {printed(where)}")
json.dump(out, open(_loc(_OLD_HERE, "rewrite_examples.json"), "w"), indent=1)
