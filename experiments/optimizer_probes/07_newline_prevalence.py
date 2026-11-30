import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc
BASE=(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE='))
cols=[('bird','bird_text','content'),('enron','emails','body'),('enron','emails','subject'),
      ('imdb','title_basics','primarytitle'),('webpages','pages','content'),
      ('dblp','dblp_large','title'),('us_acc','us_accidents','description'),
      ('prosite','protein_seq','sequence')]
print(f"{'db':9} {'table':14} {'column':14} {'rows':>10} {'with newline':>13} {'pct':>7}")
for db,t,c in cols:
    try:
        cn=pyodbc.connect(BASE+db, timeout=30); cn.timeout=600; cur=cn.cursor()
        cur.execute(f"SELECT COUNT(*), SUM(CASE WHEN [{c}] LIKE '%'+CHAR(10)+'%' OR [{c}] LIKE '%'+CHAR(13)+'%' THEN 1 ELSE 0 END) FROM [{t}]")
        n,k = cur.fetchone(); k = k or 0
        print(f"{db:9} {t:14} {c:14} {n:10,} {k:13,} {100*k/n:6.1f}%")
    except Exception as e:
        print(f"{db:9} {t:14} {c:14}  ERROR {str(e)[:50]}")
