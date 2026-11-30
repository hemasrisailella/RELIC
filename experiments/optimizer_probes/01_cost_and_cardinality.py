import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc, json, os, xml.etree.ElementTree as ET
B=(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'))
cn=pyodbc.connect(B,timeout=30); cn.timeout=300; cur=cn.cursor()
NS='{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
cur.execute("SELECT SUM(p.rows) FROM sys.partitions p WHERE p.object_id=OBJECT_ID('orders') AND p.index_id IN (0,1)"); N=int(cur.fetchone()[0])
print(f"orders rows = {N:,}\n")
def est(sql):
    cur.execute("SET SHOWPLAN_XML ON"); cur.execute(sql); x=cur.fetchone()[0]
    while cur.nextset():
        try: x=cur.fetchone()[0]
        except Exception: pass
    cur.execute("SET SHOWPLAN_XML OFF")
    r=ET.fromstring(x); st=r.find(f'.//{NS}StmtSimple')
    scan=None
    for rel in r.iter(f'{NS}RelOp'):
        if rel.get('PhysicalOp') in ('Table Scan','Clustered Index Scan','Index Scan'):
            scan=rel; break
    return float(st.get('StatementEstRows')), float(st.get('StatementSubTreeCost')), \
           (float(scan.get('EstimateCPU')) if scan is not None else None)
cases=[
 ("REGEXP_LIKE 'quickly'",              "REGEXP_LIKE(o_comment,'quickly')"),
 ("REGEXP_LIKE '^quickly'",             "REGEXP_LIKE(o_comment,'^quickly')"),
 ("REGEXP_LIKE 'zzzzzzzznotfound'",     "REGEXP_LIKE(o_comment,'zzzzzzzznotfound')"),
 ("LIKE '%quickly%'",                   "o_comment LIKE '%quickly%'"),
 ("LIKE '%zzzzzzzznotfound%'",          "o_comment LIKE '%zzzzzzzznotfound%'"),
 ("LIKE 2-arm OR",                      "(o_comment LIKE '%quickly%' OR o_comment LIKE '%slyly%')"),
 ("LIKE 4-arm OR",                      "(o_comment LIKE '%ab%' OR o_comment LIKE '%cd%' OR o_comment LIKE '%ef%' OR o_comment LIKE '%gh%')"),
 ("LIKE AND REGEXP_LIKE",               "o_comment LIKE '%quickly%' AND REGEXP_LIKE(o_comment,'quick.y')"),
 ("CASE(LIKE then REGEXP)",             "CASE WHEN o_comment LIKE '%quickly%' THEN (CASE WHEN REGEXP_LIKE(o_comment,'quick.y') THEN 1 ELSE 0 END) ELSE 0 END = 1"),
]
print(f"{'predicate':34} {'est rows':>12} {'sel%':>7} {'subtree cost':>13} {'scan CPU':>9}")
OUT = {"rows": N, "cases": {}}
for lbl,p in cases:
    try:
        r,c,cpu = est(f"SELECT * FROM orders WHERE {p}")
        OUT["cases"][lbl] = dict(est_rows=r, sel_pct=100*r/N, subtree_cost=c, scan_cpu=cpu)
        print(f"{lbl:34} {r:12,.0f} {100*r/N:6.2f}% {c:13.4f} {cpu if cpu is None else f'{cpu:9.5f}'}")
    except Exception as e:
        print(f"{lbl:34}  ERROR {str(e)[:60]}")
json.dump(OUT, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mssql_cost_and_cardinality.json"), "w"), indent=1)
