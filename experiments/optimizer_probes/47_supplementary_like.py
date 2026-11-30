#!/usr/bin/env python3
"""Does LIKE '_' match one supplementary character (a UTF-16 surrogate pair) under the workload's collations?
Three rows in a temporary table, under each collation the target columns use; nothing touches the data.
  python3 experiments/optimizer_probes/47_supplementary_like.py   -> optimizer_probes/supplementary_like.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
import os, sys, json
HERE = os.path.dirname(os.path.abspath(__file__)); pass
import harness as M
ROWS = [("a" + "\U0001F600" + "b", "a + U+1F600 + b"), ("axb", "axb"), ("ab", "ab")]
TESTS = [("LIKE a_b", "c LIKE N'a_b'"), ("LIKE a__b", "c LIKE N'a__b'"), ("LIKE a[^x]b", "c LIKE N'a[^x]b'"),
         ("LIKE a[^x][^x]b", "c LIKE N'a[^x][^x]b'"), ("LIKE %_%_% (2+ chars)", "c LIKE N'%_%_%'"),
         ("REGEXP ^a.b$", "REGEXP_LIKE(c, N'^a.b$')"), ("REGEXP ^a..b$", "REGEXP_LIKE(c, N'^a..b$')")]
con, cur = M.connect("enron"); out = {}
for coll in ("Latin1_General_100_BIN2", "Latin1_General_100_BIN2_UTF8"):
    cur.execute("IF OBJECT_ID('tempdb..#t') IS NOT NULL DROP TABLE #t")
    cur.execute(f"CREATE TABLE #t (id int, c NVARCHAR(20) COLLATE {coll})")
    for i, (v, _) in enumerate(ROWS):
        cur.execute("INSERT INTO #t VALUES (?, ?)", i, v)
    cur.execute("SELECT id, LEN(c), DATALENGTH(c) FROM #t ORDER BY id")
    lens = {ROWS[i][1]: dict(len=l, bytes=b) for i, l, b in cur.fetchall()}
    res = {}
    for name, pred in TESTS:
        cur.execute(f"SELECT id FROM #t WHERE {pred} ORDER BY id")
        res[name] = [ROWS[r[0]][1] for r in cur.fetchall()]
    out[coll] = dict(lengths=lens, matches=res)
    print(f"== {coll}"); print("   LEN/DATALENGTH:", lens)
    for k, v in res.items(): print(f"   {k:24} -> {v}")
json.dump(out, open(_loc(_OLD_HERE, "supplementary_like.json"), "w"), indent=1, ensure_ascii=False)
