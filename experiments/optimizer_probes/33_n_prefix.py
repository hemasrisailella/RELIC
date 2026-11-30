#!/usr/bin/env python3
"""Does a LIKE pattern without the N prefix survive non-ASCII characters on an NVARCHAR column?
A plain '...' literal is converted to the database's code page first, so a character outside
it (U+212A Kelvin sign, U+017F long s, Greek) may become '?'. Compares each pattern written
plain and N-prefixed against values containing those characters. Temp table only.
  python3 experiments/optimizer_probes/33_n_prefix.py  ->  n_prefix.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import json, pyodbc
cur = pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'), timeout=30).cursor()
cp = cur.execute("SELECT CAST(DATABASEPROPERTYEX(DB_NAME(),'Collation') AS NVARCHAR(128)), CAST(COLLATIONPROPERTY(CAST(DATABASEPROPERTYEX(DB_NAME(),'Collation') AS NVARCHAR(128)),'CodePage') AS INT)").fetchone()
cur.execute("CREATE TABLE #n (i INT, c NVARCHAR(20) COLLATE Latin1_General_100_BIN2)")
cur.execute("INSERT INTO #n VALUES (1,N'ok'),(2,N'oK'),(3,N'ſun'),(4,N'αβ'),(5,N'o?')")
CASES = [("(?i)ok  ->", "[oO][kKK]"), ("(?i)sun ->", "[sSſ]un"), ("Greek   ->", "αβ")]
out = dict(db_collation=cp[0], code_page=cp[1], cases=[])
rx = {"(?i)ok  ->": "(?i)ok", "(?i)sun ->": "(?i)sun", "Greek   ->": "αβ"}
for lab, body in CASES:
    plain = sorted(r[0] for r in cur.execute(f"SELECT i FROM #n WHERE c LIKE '{body}'").fetchall())
    nlit = sorted(r[0] for r in cur.execute(f"SELECT i FROM #n WHERE c LIKE N'{body}'").fetchall())
    truth = sorted(r[0] for r in cur.execute(f"SELECT i FROM #n WHERE REGEXP_LIKE(c, N'^{rx[lab]}$')").fetchall())
    out["cases"].append(dict(pattern=body, plain=plain, n_prefixed=nlit, regexp=truth))
    print(f"{lab} LIKE '{body}': plain {plain}   N'' {nlit}   REGEXP {truth}")
print("database collation", cp[0], "code page", cp[1])
json.dump(out, open("n_prefix.json", "w"), indent=1, ensure_ascii=False)
