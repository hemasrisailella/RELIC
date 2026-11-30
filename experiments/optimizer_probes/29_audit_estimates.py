#!/usr/bin/env python3
"""Claims of Section 4 that had no recorded probe, on tpch orders.o_comment (15 M rows):
the scan's per-row cost with no predicate, the estimates and access paths of a bracket
expression and of the NCHAR(10)-concatenated [^\\n] form against their literal
counterparts, and how many rows 'quickly' actually matches. SHOWPLAN only, except the one
COUNT. Writes audit_estimates.json.   python3 experiments/optimizer_probes/29_audit_estimates.py"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import json, re, pyodbc
from xml.etree import ElementTree as ET
NS = '{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
cn = pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'), timeout=30)
cn.timeout = 900; cur = cn.cursor()


def plan(sql):
    cur.execute("SET SHOWPLAN_XML ON"); cur.execute(sql); x = cur.fetchone()[0]
    while cur.nextset():
        pass
    cur.execute("SET SHOWPLAN_XML OFF")
    r = ET.fromstring(x)
    stmt = r.find(f".//{NS}StmtSimple")
    ops = [(o.get("PhysicalOp"), float(o.get("EstimateRows")), float(o.get("EstimateCPU")))
           for o in r.iter(f"{NS}RelOp")]
    return dict(est_rows=float(stmt.get("StatementEstRows")), cost=float(stmt.get("StatementSubTreeCost")),
                ops=[o[0] for o in ops], scan_cpu=[o[2] for o in ops if "Scan" in o[0]])


out = {}
Q = {
    "no predicate": "SELECT * FROM orders",
    "regexp quickly": "SELECT * FROM orders WHERE REGEXP_LIKE(o_comment, 'quickly')",
    "like %quickly%": "SELECT * FROM orders WHERE o_comment LIKE '%quickly%'",
    "like %quick[a-z]y%": "SELECT * FROM orders WHERE o_comment LIKE '%quick[a-z]y%'",
    "like quickly%": "SELECT * FROM orders WHERE o_comment LIKE 'quickly%'",
    "like quickl[xyz]%": "SELECT * FROM orders WHERE o_comment LIKE 'quickl[xyz]%'",
    "like quickl[^NCHAR10]%": "SELECT * FROM orders WHERE o_comment LIKE N'quickl[^' + NCHAR(10) + N']%'",
}
for k, q in Q.items():
    out[k] = plan(q)
    print(f"{k:24} est_rows {out[k]['est_rows']:>12,.0f}  cost {out[k]['cost']:9.3f}  scan_cpu {out[k]['scan_cpu']}  ops {out[k]['ops'][:4]}", flush=True)
n = cur.execute("SELECT COUNT_BIG(*) FROM orders").fetchone()[0]
m = cur.execute("SELECT COUNT_BIG(*) FROM orders WHERE o_comment LIKE '%quickly%'").fetchone()[0]
out["rows"] = n; out["quickly_matches"] = m
print(f"orders {n:,} rows; '%quickly%' matches {m:,} ({100*m/n:.2f}%)")
json.dump(out, open("audit_estimates.json", "w"), indent=1)
