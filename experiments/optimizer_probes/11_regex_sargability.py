import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc, json, os, xml.etree.ElementTree as ET
NS='{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
cn=pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'),timeout=30)
cn.timeout=300; cur=cn.cursor()
cur.execute("SELECT name FROM sys.indexes WHERE object_id=OBJECT_ID('orders') AND name IS NOT NULL")
print("indexes on orders:", [r[0] for r in cur.fetchall()])
def plan(sql):
    cur.execute("SET SHOWPLAN_XML ON"); cur.execute(sql); x=cur.fetchone()[0]
    while cur.nextset():
        try: x=cur.fetchone()[0]
        except Exception: pass
    cur.execute("SET SHOWPLAN_XML OFF")
    r=ET.fromstring(x); st=r.find(f'.//{NS}StmtSimple')
    ops=[o.get('PhysicalOp') for o in r.iter(f'{NS}RelOp')]
    return float(st.get('StatementEstRows')), float(st.get('StatementSubTreeCost')), ops
cases=[
 ("REGEXP_LIKE anchored  '^quickly'", "REGEXP_LIKE(o_comment,'^quickly')"),
 ("REGEXP_LIKE anchored+quantifier",  "REGEXP_LIKE(o_comment,'^quick[a-z]+')"),
 ("REGEXP_LIKE unanchored",           "REGEXP_LIKE(o_comment,'quickly')"),
 ("LIKE prefix (known sargable)",     "o_comment LIKE 'quickly%'"),
]
print(f"\n{'predicate':34} {'est rows':>12} {'cost':>9}  plan")
OUT = {}
for lbl,p in cases:
    try:
        r,c,ops = plan(f"SELECT * FROM orders WHERE {p}")
        OUT[lbl] = dict(est_rows=r, subtree_cost=c, ops=ops)
        print(f"{lbl:34} {r:12,.0f} {c:9.2f}  {' -> '.join(ops)}")
    except Exception as e:
        print(f"{lbl:34} ERROR {str(e)[:60]}")
json.dump(OUT, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mssql_regex_sargability.json"), "w"), indent=1)
