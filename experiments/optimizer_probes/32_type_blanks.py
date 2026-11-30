#!/usr/bin/env python3
"""Do REGEXP_LIKE and LIKE treat trailing blanks the same way on each string type? Stores
'ab ', 'ab', 'abc' in VARCHAR, CHAR, NVARCHAR and NCHAR columns (binary collation) and
compares end-anchored predicates. Temp tables only.   python3 experiments/optimizer_probes/32_type_blanks.py -> type_blanks.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import json, pyodbc
cur = pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=master'), timeout=30).cursor()
PAIRS = [("REGEXP_LIKE(c,'^...$')", "c LIKE '___'"), ("REGEXP_LIKE(c,'^ab$')", "c LIKE 'ab'"),
         ("REGEXP_LIKE(c,'b $')", "c LIKE '%b '"), ("REGEXP_LIKE(c,'^ab.$')", "c LIKE 'ab_'")]
out = {}
for typ in ("VARCHAR(10)", "CHAR(10)", "NVARCHAR(10)", "NCHAR(10)"):
    cur.execute("IF OBJECT_ID('tempdb..#v') IS NOT NULL DROP TABLE #v")
    cur.execute(f"CREATE TABLE #v (i INT, c {typ} COLLATE Latin1_General_100_BIN2)")
    cur.execute("INSERT INTO #v VALUES (1,'ab '),(2,'ab'),(3,'abc')")
    rows = []
    for rx, lk in PAIRS:
        a = sorted(r[0] for r in cur.execute(f"SELECT i FROM #v WHERE {rx}").fetchall())
        b = sorted(r[0] for r in cur.execute(f"SELECT i FROM #v WHERE {lk}").fetchall())
        rows.append(dict(regex=rx, like=lk, regex_rows=a, like_rows=b, agree=a == b))
    out[typ] = rows
    print(f"{typ:13} agree on {sum(r['agree'] for r in rows)}/{len(rows)} pairs")
json.dump(out, open("type_blanks.json", "w"), indent=1)
