import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc, json, os, xml.etree.ElementTree as ET
NS='{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
def conn(db):
    c=pyodbc.connect('DRIVER={ODBC Driver 18 for SQL Server};SERVER=' + _layout.MSSQL_SERVER + ';UID=' + _layout.MSSQL_USER + ';PWD=' + _layout.MSSQL_PASSWORD +
      f';TrustServerCertificate=yes;Encrypt=optional;DATABASE={db}',timeout=30)
    c.timeout=300; return c
def est(cur,sql):
    cur.execute("SET SHOWPLAN_XML ON"); cur.execute(sql); x=cur.fetchone()[0]
    while cur.nextset():
        try: x=cur.fetchone()[0]
        except Exception: pass
    cur.execute("SET SHOWPLAN_XML OFF")
    st=ET.fromstring(x).find(f'.//{NS}StmtSimple')
    return float(st.get('StatementEstRows'))
# target columns of the campaign; row counts from metadata, so the probe stays compile-only
targets=[('tpch_10gb','lineitem','l_comment'),('tpch_10gb','orders','o_comment'),
         ('us_acc','us_accidents','description'),('imdb','name_basics','primaryname'),
         ('dblp','dblp_large','title'),('enron','emails','subject'),
         ('prosite','protein_seq','sequence'),('bird','bird_text','content')]
print(f"{'db.table.column':36} {'rows':>12} {'REGEXP est':>12} {'sel%':>7} {'LIKE rare est':>14} {'sel%':>7}")
OUT = {}
for db,t,c in targets:
    try:
        cn=conn(db); cur=cn.cursor()
        cur.execute(f"SELECT SUM(p.rows) FROM sys.partitions p WHERE p.object_id=OBJECT_ID('{t}') AND p.index_id IN (0,1)"); N=int(cur.fetchone()[0])
        r1=est(cur,f"SELECT * FROM [{t}] WHERE REGEXP_LIKE([{c}],'zqxjk')")
        r2=est(cur,f"SELECT * FROM [{t}] WHERE [{c}] LIKE '%zqxjk%'")
        OUT[f"{db}.{t}.{c}"] = dict(rows=N, regexp_est=r1, like_est=r2)
        print(f"{db+'.'+t+'.'+c:36} {N:12,} {r1:12,.0f} {100*r1/N:6.2f}% {r2:14,.0f} {100*r2/N:6.2f}%")
    except Exception as e:
        print(f"{db+'.'+t+'.'+c:36}  ERROR {str(e)[:50]}")
json.dump(OUT, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mssql_nine_percent.json"), "w"), indent=1)
