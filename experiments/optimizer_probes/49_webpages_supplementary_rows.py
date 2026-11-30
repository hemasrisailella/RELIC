#!/usr/bin/env python3
"""WEBPAGES holds rows with characters outside the BMP. On exactly those rows, does each of the 1,000 WEBPAGES queries'
rewrite (Stage 1's predicate, as in the overhead run) return the same rows as its original REGEXP_LIKE? The rows are
copied into a temporary table; nothing is written to the database.
  python3 experiments/optimizer_probes/49_webpages_supplementary_rows.py   -> optimizer_probes/webpages_supplementary_rows.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE)
pass; csv.field_size_limit(sys.maxsize)
import harness as M
con, cur = M.connect("webpages")
cur.execute("IF OBJECT_ID('tempdb..#s') IS NOT NULL DROP TABLE #s")
cur.execute("SELECT IDENTITY(int, 1, 1) AS id, content INTO #s FROM pages WHERE content LIKE N'%[' + NCHAR(0xD800) + N'-' + NCHAR(0xDBFF) + N']%'")
cur.execute("SELECT COUNT(*) FROM #s"); n = cur.fetchone()[0]
U = [r for r in csv.DictReader(open(_loc(_OLD_SS, "overhead", "uncapped", "webpages.csv"), encoding="utf-8"))]
camp = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_SS, "campaign_final", "webpages.csv"), encoding="utf-8"))}
out, bad = [], []
for r in U:
    if r["status"] not in ("complete", "partial") or not r["s1_query"]:
        continue
    rx = camp[r["qid"]]["inst_regex"].replace("'", "''")
    pred = r["s1_query"].split(" where ", 1)[1].replace("content", "content")
    cur.execute(f"SELECT id FROM #s WHERE REGEXP_LIKE(content, N'{rx}')"); o = {x[0] for x in cur.fetchall()}
    cur.execute(f"SELECT id FROM #s WHERE {pred}"); w = {x[0] for x in cur.fetchall()}
    rec = dict(qid=r["qid"], status=r["status"], original=len(o), rewrite=len(w), lost=len(o - w), extra=len(w - o))
    out.append(rec)
    if o != w: bad.append(rec)
json.dump(dict(rows=n, queries=len(out), differing=bad), open(_loc(_OLD_HERE, "webpages_supplementary_rows.json"), "w"), indent=1)
print(f"{n} rows with supplementary characters; {len(out)} WEBPAGES rewrites checked; differing: {len(bad)}")
for b in bad[:15]: print("  ", b)
