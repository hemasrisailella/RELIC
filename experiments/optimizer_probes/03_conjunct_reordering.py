import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc, xml.etree.ElementTree as ET, re
NS='{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
cn=pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'),timeout=30)
cn.timeout=300; cur=cn.cursor()
def pred_text(sql):
    cur.execute("SET SHOWPLAN_XML ON"); cur.execute(sql); x=cur.fetchone()[0]
    while cur.nextset():
        try: x=cur.fetchone()[0]
        except Exception: pass
    cur.execute("SET SHOWPLAN_XML OFF")
    r=ET.fromstring(x)
    out=[]
    for pr in r.iter(f'{NS}Predicate'):
        t="".join(e.get('ScalarString') or '' for e in pr.iter() if e.get('ScalarString'))
        if t: out.append(re.sub(r'\s+',' ',t)[:230])
    return out
print("Q1: four-arm OR written FIRST, single LIKE second")
for t in pred_text("""SELECT * FROM orders WHERE
  (o_comment LIKE '%aa%' OR o_comment LIKE '%bb%' OR o_comment LIKE '%cc%' OR o_comment LIKE '%dd%')
  AND o_comment LIKE '%zzzzq%'"""): print("   ", t)
print("\nQ2: same two conjuncts, order swapped in the SQL text")
for t in pred_text("""SELECT * FROM orders WHERE
  o_comment LIKE '%zzzzq%'
  AND (o_comment LIKE '%aa%' OR o_comment LIKE '%bb%' OR o_comment LIKE '%cc%' OR o_comment LIKE '%dd%')"""): print("   ", t)
print("\nQ3: LIKE prefilter AND residual REGEXP_LIKE (unforced)")
for t in pred_text("""SELECT * FROM orders WHERE
  o_comment LIKE '%quickly%' AND REGEXP_LIKE(o_comment,'quick.y')"""): print("   ", t)
print("\nQ4: residual written FIRST")
for t in pred_text("""SELECT * FROM orders WHERE
  REGEXP_LIKE(o_comment,'quick.y') AND o_comment LIKE '%quickly%'"""): print("   ", t)
