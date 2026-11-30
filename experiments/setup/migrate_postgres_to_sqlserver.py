#!/usr/bin/env python3
"""
migrate.py -- stream a Postgres table into SQL Server, preserving types and using a
case-sensitive binary (BIN2) collation on NVARCHAR so LIKE / REGEXP_LIKE match Postgres.

NVARCHAR (UTF-16) round-trips natively through pyodbc as Python str -- no encoding
hacks -- and BIN2 gives case-sensitive, codepoint-ordered comparison (≈ Postgres LIKE).
Streaming server-side cursor -> fast_executemany; MAX columns handled via setinputsizes.

Usage: python3 experiments/setup/migrate_postgres_to_sqlserver.py <pg_db> <table> <mss_db>
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import sys, psycopg2, pyodbc, time

PG = dict(host="localhost", user="postgres", password="postgres")
MSS = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional'))
COLL = "Latin1_General_100_BIN2"   # case-sensitive · binary · Unicode (NVARCHAR)
BATCH = 20000


def mss_type(dt, clen, nprec, nscale):
    """Return (sql_type, is_max_text).

    NB PostgreSQL `text` carries no declared length, so it lands here as NVARCHAR(MAX) --
    and a large-object type cannot be an index key whatever its contents, which is why
    several short columns (imdb.primarytitle averages 20 characters) came out unindexable.
    That is an artefact of this mapping, not of the data. narrow_maxcols.py re-declares the
    ones whose values fit the 850-character key limit and indexes them."""
    dt = dt.lower()
    if dt in ("character varying", "varchar", "text"):
        if dt == "text" or not clen or clen > 4000:
            return "NVARCHAR(MAX)", True
        return f"NVARCHAR({clen})", False
    if dt in ("character", "char", "bpchar"):
        if not clen or clen > 4000:
            return "NVARCHAR(MAX)", True
        return f"NCHAR({clen})", False
    if dt == "integer":     return "INT", False
    if dt == "bigint":      return "BIGINT", False
    if dt == "smallint":    return "SMALLINT", False
    if dt in ("numeric", "decimal"):
        return (f"DECIMAL({min(nprec,38)},{nscale or 0})" if nprec else "DECIMAL(38,10)"), False
    if dt == "real":            return "REAL", False
    if dt == "double precision": return "FLOAT", False
    if dt == "boolean":     return "BIT", False
    if dt == "date":        return "DATE", False
    if dt.startswith("timestamp"): return "DATETIME2", False
    if dt.startswith("time"):      return "TIME", False
    return "NVARCHAR(MAX)", True


def main():
    pg_db, table, mss_db = sys.argv[1], sys.argv[2], sys.argv[3]
    t0 = time.time()
    pc = psycopg2.connect(dbname=pg_db, **PG)
    pcur = pc.cursor()
    pcur.execute("""SELECT column_name, data_type, character_maximum_length,
                           numeric_precision, numeric_scale
                    FROM information_schema.columns
                    WHERE table_name=%s ORDER BY ordinal_position""", (table,))
    cols = pcur.fetchall()
    if not cols:
        print(f"!! no columns for {pg_db}.{table}"); sys.exit(1)
    names, defs, ismax, isbool = [], [], [], []
    for cn, dt, cl, np, ns in cols:
        t, mx = mss_type(dt, cl, np, ns)
        names.append(cn); defs.append(f"[{cn}] {t}")
        ismax.append(mx); isbool.append(dt.lower() == "boolean")
    coldefs = ", ".join(defs)
    bool_idx = [i for i, b in enumerate(isbool) if b]

    mc = pyodbc.connect(MSS, autocommit=True)
    m = mc.cursor()
    m.execute(f"IF DB_ID('{mss_db}') IS NULL CREATE DATABASE [{mss_db}] COLLATE {COLL}")
    m.execute(f"USE [{mss_db}]")
    m.execute(f"IF OBJECT_ID('[{table}]','U') IS NOT NULL DROP TABLE [{table}]")
    m.execute(f"CREATE TABLE [{table}] ({coldefs})")
    print(f"created [{mss_db}].[{table}] ({len(names)} cols, {sum(ismax)} MAX)", flush=True)

    mc.autocommit = False
    ph = ",".join("?" * len(names))
    ins = f"INSERT INTO [{table}] ([{'],['.join(names)}]) VALUES ({ph})"
    m.fast_executemany = True
    if any(ismax):   # declare MAX text columns as data-at-execution so fast path works
        m.setinputsizes([(pyodbc.SQL_WVARCHAR, 0, 0) if mx else None for mx in ismax])

    scur = pc.cursor(name="stream"); scur.itersize = BATCH
    scur.execute(f"SELECT * FROM {table}")
    n = 0
    while True:
        rows = scur.fetchmany(BATCH)
        if not rows:
            break
        if bool_idx:
            rows = [list(r) for r in rows]
            for r in rows:
                for bi in bool_idx:
                    if r[bi] is not None:
                        r[bi] = 1 if r[bi] else 0
        m.executemany(ins, rows)
        mc.commit(); n += len(rows)
        if n % 500000 == 0 or len(rows) < BATCH:
            print(f"  {table}: {n:,} rows ({time.time()-t0:.0f}s)", flush=True)
    m.execute(f"SELECT count(*) FROM [{table}]")
    print(f"DONE [{mss_db}].[{table}] = {m.fetchone()[0]:,} rows in {time.time()-t0:.0f}s", flush=True)
    pc.close(); mc.close()


if __name__ == "__main__":
    main()
