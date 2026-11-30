#!/usr/bin/env python3
"""Re-check every number of Section 4.1 on the current build, compile-only (SHOWPLAN_XML),
on tpch orders.o_comment, plus the no-statistics BETWEEN guess in a scratch database.
Writes section41_recheck.json.     python3 experiments/optimizer_probes/34_section41_recheck.py"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import json, pyodbc
from xml.etree import ElementTree as ET
NS = '{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
CS = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE='))
cn = pyodbc.connect(CS + 'tpch_10gb', timeout=30, autocommit=True); cur = cn.cursor()


def plan(sql, c=None):
    c = c or cur
    c.execute("SET SHOWPLAN_XML ON"); c.execute(sql); x = c.fetchone()[0]
    while c.nextset():
        pass
    c.execute("SET SHOWPLAN_XML OFF")
    r = ET.fromstring(x)
    stmt = r.find(f".//{NS}StmtSimple")
    ops = list(r.iter(f"{NS}RelOp"))
    return dict(est_rows=round(float(stmt.get("StatementEstRows")), 3),
                cost=round(float(stmt.get("StatementSubTreeCost")), 3),
                ops=[o.get("PhysicalOp") for o in ops],
                parallel=any(o.get("Parallel") in ("1", "true") for o in ops),
                scan_cpu=[float(o.get("EstimateCPU")) for o in ops if "Scan" in o.get("PhysicalOp")],
                filter_cpu=[float(o.get("EstimateCPU")) for o in ops if o.get("PhysicalOp") == "Filter"],
                dop=stmt.find(f".//{NS}QueryPlan").get("DegreeOfParallelism"))


out = {"version": cur.execute("SELECT @@VERSION").fetchone()[0].split("\n")[0],
       "compat": cur.execute("SELECT compatibility_level FROM sys.databases WHERE name='tpch_10gb'").fetchone()[0]}
print(out)
WORDS = ["quickly", "furious", "pending", "carefully", "regular", "final", "express", "bold", "ironic"]
LONG = "(" + "|".join(f"{w}[a-z]{{2,9}}\\s+(de|al|fi)[^0-9]*?{w[::-1]}" for w in WORDS) + "){1,3}$"
Q = {
    "no predicate": "SELECT * FROM orders",
    "regexp 'a'": "SELECT * FROM orders WHERE REGEXP_LIKE(o_comment, N'a')",
    "regexp long": f"SELECT * FROM orders WHERE REGEXP_LIKE(o_comment, N'{LONG}')",
    "regexp quickly": "SELECT * FROM orders WHERE REGEXP_LIKE(o_comment, N'quickly')",
    "regexp ^quickly": "SELECT * FROM orders WHERE REGEXP_LIKE(o_comment, N'^quickly')",
    "regexp zzzz": "SELECT * FROM orders WHERE REGEXP_LIKE(o_comment, N'zzzzzzzznotfound')",
    "regexp quickly MIN": "SELECT * FROM orders WHERE REGEXP_LIKE(o_comment, N'quickly') OPTION (USE HINT('ASSUME_FIXED_MIN_SELECTIVITY_FOR_REGEXP'))",
    "regexp quickly MAX": "SELECT * FROM orders WHERE REGEXP_LIKE(o_comment, N'quickly') OPTION (USE HINT('ASSUME_FIXED_MAX_SELECTIVITY_FOR_REGEXP'))",
    "like %quickly%": "SELECT * FROM orders WHERE o_comment LIKE N'%quickly%'",
    "like quickly%": "SELECT * FROM orders WHERE o_comment LIKE N'quickly%'",
    "case": "SELECT * FROM orders WHERE CASE WHEN o_comment LIKE N'%quick%' THEN CASE WHEN REGEXP_LIKE(o_comment, N'quick.y') THEN 1 END END = 1",
}
for k in range(1, 10):
    Q[f"or{k}"] = "SELECT * FROM orders WHERE " + " OR ".join(f"o_comment LIKE N'%{w}%'" for w in WORDS[:k])
for k, q in Q.items():
    out[k] = plan(q)
    p = out[k]
    print(f"{k:20} rows {p['est_rows']:>13,.1f} ({100*p['est_rows']/15e6:6.2f}%) cost {p['cost']:9.3f} "
          f"scanCPU {p['scan_cpu']} filterCPU {p['filter_cpu']} par {p['parallel']} dop {p['dop']} ops {p['ops'][:5]}", flush=True)

# BETWEEN / two-sided range / REGEXP without statistics, at the server's compat level
cur.execute("IF DB_ID('relic_scratch') IS NOT NULL DROP DATABASE relic_scratch")
cur.execute("CREATE DATABASE relic_scratch")
cur.execute("ALTER DATABASE relic_scratch SET AUTO_CREATE_STATISTICS OFF")
s = pyodbc.connect(CS + 'relic_scratch', timeout=30, autocommit=True).cursor()
s.execute("CREATE TABLE t (a INT NOT NULL, s NVARCHAR(100) COLLATE Latin1_General_100_BIN2 NOT NULL)")
s.execute("INSERT t SELECT TOP (1000000) ROW_NUMBER() OVER (ORDER BY (SELECT 1)), N'x' "
          "FROM sys.all_objects a CROSS JOIN sys.all_objects b CROSS JOIN sys.all_objects c")
out["scratch_compat"] = s.execute("SELECT compatibility_level FROM sys.databases WHERE name='relic_scratch'").fetchone()[0]
out["scratch_stats"] = s.execute("SELECT COUNT(*) FROM sys.stats WHERE object_id=OBJECT_ID('t')").fetchone()[0]
for k, q in {"between": "SELECT * FROM t WHERE a BETWEEN 10 AND 20",
             "gt_and_lt": "SELECT * FROM t WHERE a > 10 AND a < 20",
             "gt": "SELECT * FROM t WHERE a > 10",
             "eq": "SELECT * FROM t WHERE a = 10",
             "regexp": "SELECT * FROM t WHERE REGEXP_LIKE(s, N'q')",
             "between legacyCE": "SELECT * FROM t WHERE a BETWEEN 10 AND 20 OPTION (USE HINT('FORCE_LEGACY_CARDINALITY_ESTIMATION'))",
             "gt_and_lt legacyCE": "SELECT * FROM t WHERE a > 10 AND a < 20 OPTION (USE HINT('FORCE_LEGACY_CARDINALITY_ESTIMATION'))",
             }.items():
    out["nostats " + k] = plan(q, s)
    print(f"nostats {k:20} {out['nostats ' + k]['est_rows']/1e4:.4f}%", flush=True)
print("scratch compat", out["scratch_compat"], "stats", out["scratch_stats"])
s.connection.close()
cur.execute("DROP DATABASE relic_scratch")
json.dump(out, open("section41_recheck.json", "w"), indent=1)
