import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc, time
BASE=(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=enron'))
cn=pyodbc.connect(BASE,timeout=30); cn.timeout=900; cur=cn.cursor()

def run(label, sql):
    t=time.time(); cur.execute(sql); n=cur.fetchone()[0]
    print(f"    {label:38} {n:>9,}   ({time.time()-t:5.1f}s)")
    return n

print("PATTERN 1:  [ST].[RK]   on emails.body")
a=run("REGEXP_LIKE  (no flag, s=false)", "SELECT COUNT(*) FROM emails WHERE REGEXP_LIKE(body,'[ST].[RK]')")
b=run("REGEXP_LIKE  WITH 's' flag",      "SELECT COUNT(*) FROM emails WHERE REGEXP_LIKE(body,'[ST].[RK]','s')")
c=run("our LIKE translation (_ for .)",  "SELECT COUNT(*) FROM emails WHERE body LIKE '%S_R%' OR body LIKE '%S_K%' OR body LIKE '%T_R%' OR body LIKE '%T_K%'")
d=run("LIKE with [^newline] for .",      "SELECT COUNT(*) FROM emails WHERE body LIKE '%[ST][^'+CHAR(10)+'][RK]%'")
print(f"    -> s-flag regex == our LIKE ?  {'YES' if b==c else 'NO'}")
print(f"    -> [^nl] LIKE  == plain regex? {'YES' if d==a else 'NO'}")
print()
print("PATTERN 2:  ^.*[a-z].*$   on emails.body")
a2=run("REGEXP_LIKE  (no flag, s=false)", "SELECT COUNT(*) FROM emails WHERE REGEXP_LIKE(body,'^.*[a-z].*$')")
b2=run("REGEXP_LIKE  WITH 's' flag",      "SELECT COUNT(*) FROM emails WHERE REGEXP_LIKE(body,'^.*[a-z].*$','s')")
