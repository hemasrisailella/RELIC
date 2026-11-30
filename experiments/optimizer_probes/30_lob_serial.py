#!/usr/bin/env python3
"""Does a large-object column in the output keep a REGEXP_LIKE plan serial? For each dataset
given, compile (SHOWPLAN only) the same REGEXP_LIKE query selecting only the bounded target
column, and selecting it plus one NVARCHAR(MAX) column, and report whether each plan is
parallel.   python3 experiments/optimizer_probes/30_lob_serial.py dblp:dblp_large:title [...]"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import sys, json, pyodbc
NS = '{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
out = {}
for spec in sys.argv[1:]:
    db, tbl, col = spec.split(":")
    cn = pyodbc.connect('DRIVER={ODBC Driver 18 for SQL Server};SERVER=' + _layout.MSSQL_SERVER + ';UID=' + _layout.MSSQL_USER + ';PWD=' + _layout.MSSQL_PASSWORD + ';'
                        f'TrustServerCertificate=yes;Encrypt=optional;DATABASE={db}', timeout=30)
    cur = cn.cursor()
    lobs = [r[0] for r in cur.execute(
        "SELECT c.name FROM sys.columns c JOIN sys.types t ON c.user_type_id=t.user_type_id "
        "WHERE c.object_id=OBJECT_ID(?) AND c.max_length=-1", tbl).fetchall()]

    def par(sel):
        cur.execute("SET SHOWPLAN_XML ON")
        cur.execute(f"SELECT {sel} FROM {tbl} WHERE REGEXP_LIKE({col}, 'data.*base')")
        x = cur.fetchone()[0]
        while cur.nextset():
            pass
        cur.execute("SET SHOWPLAN_XML OFF")
        return 'PhysicalOp="Parallelism"' in x
    res = {"target only": par(col)}
    for l in lobs[:3]:
        res[f"+ {l} (MAX)"] = par(f"{col}, [{l}]")
    res["SELECT *"] = par("*")
    out[spec] = dict(lob_columns=lobs, parallel=res)
    print(spec, "LOB columns:", lobs, "| parallel:", res, flush=True)
json.dump(out, open("lob_serial.json", "w"), indent=1)
