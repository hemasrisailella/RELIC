import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc, xml.etree.ElementTree as ET, re
NS='{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
cn=pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'),timeout=30)
cn.timeout=300; cur=cn.cursor()
def pred(sql):
    cur.execute("SET SHOWPLAN_XML ON"); cur.execute(sql); x=cur.fetchone()[0]
    while cur.nextset():
        try: x=cur.fetchone()[0]
        except Exception: pass
    cur.execute("SET SHOWPLAN_XML OFF")
    r=ET.fromstring(x); out=[]
    for pr in r.iter(f'{NS}Predicate'):
        t="".join(e.get('ScalarString') or '' for e in pr.iter() if e.get('ScalarString'))
        if t: out.append(re.sub(r'\s+',' ',t).replace('[tpch_10gb].[dbo].[orders].',''))
    return out
OR4="(o_comment LIKE '%aa%' OR o_comment LIKE '%bb%' OR o_comment LIKE '%cc%' OR o_comment LIKE '%dd%')"
RX="REGEXP_LIKE(o_comment,'aa.bb')"
print("THE STAGE-2 CASE: OR-group prefilter (est 19.75%, probe 15) AND residual regex (est 9%)")
print("\n  (a) prefilter written FIRST, as Stage 1 emits it:")
for t in pred(f"SELECT * FROM orders WHERE {OR4} AND {RX}"):
    first = 'regexp_like' if t.strip().lower().startswith('regexp_like') else 'LIKE group'
    print(f"      evaluated first -> {first}")
    print(f"      {t[:200]}")
print("\n  (b) residual written FIRST:")
for t in pred(f"SELECT * FROM orders WHERE {RX} AND {OR4}"):
    first = 'regexp_like' if t.strip().lower().startswith('regexp_like') else 'LIKE group'
    print(f"      evaluated first -> {first}")
    print(f"      {t[:200]}")
print("\n  (c) with CASE forcing:")
for t in pred(f"SELECT * FROM orders WHERE CASE WHEN {OR4} THEN (CASE WHEN {RX} THEN 1 ELSE 0 END) ELSE 0 END = 1"):
    print(f"      {t[:260]}")
