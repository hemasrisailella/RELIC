#!/usr/bin/env python3
"""Do REGEXP_LIKE and LIKE see a fixed-width NCHAR(n) value the same way? Four of our target
columns are NCHAR. Stores 'abc', 'xabc', 'abcx' in NCHAR(10) under the binary collation and
compares end-anchored and blank-sensitive predicates on both sides. Temp table only.
  python3 experiments/optimizer_probes/31_nchar_padding.py   ->  nchar_padding.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import json, pyodbc
cn = pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=master'), timeout=30)
cur = cn.cursor()
cur.execute("CREATE TABLE #p (i INT, c NCHAR(10) COLLATE Latin1_General_100_BIN2)")
cur.execute("INSERT INTO #p VALUES (1,N'abc'),(2,N'xabc'),(3,N'abcx')")
PAIRS = [("REGEXP_LIKE(c, 'abc$')", "c LIKE '%abc'"), ("REGEXP_LIKE(c, '^abc$')", "c LIKE 'abc'"),
         ("REGEXP_LIKE(c, 'abc ')", "c LIKE '%abc %'"), ("REGEXP_LIKE(c, '^abc')", "c LIKE 'abc%'"),
         ("REGEXP_LIKE(c, 'c.$')", "c LIKE '%c_'")]
out = []
for rx, lk in PAIRS:
    a = sorted(r[0] for r in cur.execute(f"SELECT i FROM #p WHERE {rx}").fetchall())
    b = sorted(r[0] for r in cur.execute(f"SELECT i FROM #p WHERE {lk}").fetchall())
    out.append(dict(regex=rx, like=lk, regex_rows=a, like_rows=b, agree=a == b))
    print(f"{rx:26} {a}   {lk:18} {b}   {'agree' if a == b else 'DIFFER'}")
json.dump(out, open("nchar_padding.json", "w"), indent=1)
