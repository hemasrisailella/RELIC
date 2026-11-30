import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc
MSS = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional'))
cur = pyodbc.connect(MSS, timeout=10).cursor()
def probe(label, pred, val=None):
    # REGEXP_LIKE is a predicate: use it in WHERE and count
    q = f"SELECT COUNT(*) FROM (SELECT 1 AS x) t WHERE {pred}"
    try:
        cur.execute(q); print(f"  {label:34} -> {'TRUE ' if cur.fetchone()[0] else 'FALSE'}")
    except Exception as e:
        msg = str(e); print(f"  {label:34} -> ERROR {msg[msg.find(']SQL Server]')+12:][:80] if ']SQL Server]' in msg else msg[:80]}")
print("REGEXP_LIKE semantics (SQL Server 2025 RC1):")
probe("dot matches newline?",              "REGEXP_LIKE('a'+CHAR(10)+'b','a.b')")
probe("dot matches newline WITH s flag",   "REGEXP_LIKE('a'+CHAR(10)+'b','a.b','s')")
probe("dot matches ordinary char (sanity)","REGEXP_LIKE('axb','a.b')")
probe("regex case-insensitive?",           "REGEXP_LIKE('ABC','[a-z]')")
probe("regex w/ i flag",                   "REGEXP_LIKE('ABC','[a-z]','i')")
probe("^$ per-line (m) by default?",       "REGEXP_LIKE('a'+CHAR(10)+'b','^b$')")
probe("^$ per-line WITH m flag",           "REGEXP_LIKE('a'+CHAR(10)+'b','^b$','m')")
print()
print("LIKE semantics:")
probe("underscore matches newline?",       "'a'+CHAR(10)+'b' LIKE '%a_b%'")
probe("LIKE case-insensitive (server coll)","'ABC' LIKE '%a%'")
probe("LIKE case-sensitive under BIN2",    "'ABC' COLLATE Latin1_General_100_BIN2 LIKE '%a%'")
probe("LIKE negated class [^]",            "'axb' LIKE '%a[^" + "y" + "]b%'")
probe("LIKE [^newline] form",              "'axb' LIKE '%a[^'+CHAR(10)+']b%'")
probe("LIKE [^newline] rejects newline",   "'a'+CHAR(10)+'b' LIKE '%a[^'+CHAR(10)+']b%'")
