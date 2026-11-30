#!/usr/bin/env python3
"""The fixed converter on the workload's two columns that hold supplementary characters (WEBPAGES pages.content, 65
rows; IMDB name_basics.primaryname, 1 row): Stage 1 with the column declared (Stage1Converter(supplementary=...)),
every query on that column, original REGEXP_LIKE against the rewrite on exactly those rows (copied to a temporary table).
  python3 experiments/optimizer_probes/51_supplementary_fix_check.py   -> optimizer_probes/supplementary_fix_check.json
"""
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
import harness as M
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
SUP = {("pages", "content"), ("name_basics", "primaryname")}
s1 = Stage1Converter(min_len=1, engine="sqlserver", supplementary=SUP); _rt.set_column_newline(True); _rt._ENGINE.set("sqlserver")
out = {}
for ds, db, tbl, col in (("webpages", "webpages", "pages", "content"), ("imdb", "imdb", "name_basics", "primaryname")):
    con, cur = M.connect(db)
    cur.execute("IF OBJECT_ID('tempdb..#s') IS NOT NULL DROP TABLE #s")
    cur.execute(f"SELECT IDENTITY(int, 1, 1) AS id, [{col}] INTO #s FROM [{tbl}] WHERE [{col}] LIKE N'%[' + NCHAR(0xD800) + N'-' + NCHAR(0xDBFF) + N']%'")   # same column name: the predicate runs verbatim
    cur.execute("SELECT COUNT(*) FROM #s"); n = cur.fetchone()[0]
    camp = [r for r in csv.DictReader(open(_loc(_OLD_SS, "campaign_final", f"{ds}.csv"), encoding="utf-8")) if r["column"] == col]
    checked, bad, kinds = 0, [], {}
    for r in camp:
        rx = r["inst_regex"].replace("'", "''")
        c = s1.convert(f"select * from {tbl} where regexp_like({col},N'{rx}')")
        kinds[c.status] = kinds.get(c.status, 0) + 1
        if not c.naive_query:
            continue
        pred = c.naive_query.split(" where ", 1)[1]
        cur.execute(f"SELECT id FROM #s WHERE REGEXP_LIKE({col}, N'{rx}')"); o = {x[0] for x in cur.fetchall()}
        cur.execute(f"SELECT id FROM #s WHERE {pred}"); w = {x[0] for x in cur.fetchall()}
        checked += 1
        if o != w: bad.append(dict(qid=r["qid"], status=c.status, lost=len(o - w), extra=len(w - o)))
    out[ds] = dict(rows=n, queries=len(camp), statuses=kinds, checked=checked, differing=bad)
    print(f"{ds}: {n} supplementary rows; {len(camp)} queries ({kinds}); {checked} rewrites checked; differing {len(bad)}")
    con.close()
json.dump(out, open(_loc(_OLD_HERE, "supplementary_fix_check.json"), "w"), indent=1)
