import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc
BASE=(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional'))
targets={('bird_text','content'),('emails','body'),('emails','subject'),('pages','content'),
         ('title_basics','primarytitle'),('name_basics','primaryname'),('dblp_large','title'),
         ('dblp_large','authors'),('item','i_item_desc'),('protein_seq','sequence'),
         ('us_accidents','description'),('lineitem','l_comment'),('orders','o_comment'),
         ('customer','c_email_address'),('customer','c_last_name'),('part','p_name'),
         ('item','i_product_name'),('customer','c_phone')}
Q="""SELECT t.name,c.name,ty.name,c.max_length,c.collation_name
     FROM sys.columns c JOIN sys.tables t ON t.object_id=c.object_id
     JOIN sys.types ty ON ty.user_type_id=c.user_type_id
     WHERE c.collation_name IS NOT NULL"""
print(f"  {'db':12} {'table':15} {'column':17} {'type':14} collation")
seen=set()
for d in ['bird','dblp','dsb_10gb','enron','imdb','prosite','tpc_ds_10gb','tpch_10gb','us_acc','webpages']:
    try:
        cur=pyodbc.connect(BASE+f';DATABASE={d}',timeout=15).cursor(); cur.execute(Q)
        for t,col,ty,ml,coll in cur.fetchall():
            if (t.lower(),col.lower()) in targets:
                print(f"  {d:12} {t:15} {col:17} {ty+'('+('max' if ml==-1 else str(ml//2 if ty.startswith('n') else ml))+')':14} {coll}")
                seen.add(coll)
    except Exception as e:
        print(f"  {d:12} ERROR {str(e)[:70]}")
print()
print("distinct collations on target columns:", seen)
