#!/usr/bin/env python3
"""Row counts, on-disk size and average column length for every target table on SQL Server.
Backs the dataset-characteristics table in the paper. Uses catalog views only -- no scans
except AVG(LEN()), which is cheap relative to the campaign."""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc
BASE=(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE='))
T=[('Webpages','webpages','pages',['content']),
   ('BIRD','bird','bird_text',['content']),
   ('PROSITE','prosite','protein_seq',['sequence']),
   ('DSB','dsb_10gb','item',['i_item_desc']),
   ('TPC-DS','tpc_ds_10gb','item',['i_item_desc','i_product_name']),
   ('TPC-DS','tpc_ds_10gb','customer',['c_last_name','c_email_address']),
   ('Enron','enron','emails',['body','subject']),
   ('DBLP','dblp','dblp_large',['title','authors']),
   ('US-Accidents','us_acc','us_accidents',['description']),
   ('IMDB','imdb','title_basics',['primarytitle']),
   ('IMDB','imdb','name_basics',['primaryname']),
   ('TPC-H','tpch_10gb','orders',['o_comment']),
   ('TPC-H','tpch_10gb','lineitem',['l_comment']),
   ('TPC-H','tpch_10gb','part',['p_name']),
   ('TPC-H','tpch_10gb','customer',['c_phone'])]
print(f"{'dataset':13} {'table':14} {'column':17} {'rows':>12} {'size':>10} {'avglen':>8}")
for ds,db,tbl,cols in T:
    try:
        cn=pyodbc.connect(BASE+db,timeout=30); cn.timeout=900; cur=cn.cursor()
        # rows and size must be read SEPARATELY: joining partitions to allocation_units
        # yields one row per allocation unit (IN_ROW / LOB / ROW_OVERFLOW), so summing
        # p.rows over that join multiplies the count by the number of units -- 3x for any
        # table carrying an NVARCHAR(max) column.
        cur.execute(f"""SELECT SUM(p.rows) FROM sys.partitions p
                        WHERE p.object_id=OBJECT_ID('{tbl}') AND p.index_id IN (0,1)""")
        rows = cur.fetchone()[0]
        cur.execute(f"""SELECT SUM(a.total_pages)*8.0/1024
                        FROM sys.partitions p JOIN sys.allocation_units a
                          ON a.container_id=p.partition_id
                        WHERE p.object_id=OBJECT_ID('{tbl}') AND p.index_id IN (0,1)""")
        mb = cur.fetchone()[0]
        for c in cols:
            cur.execute(f"SELECT AVG(CAST(LEN([{c}]) AS FLOAT)) FROM [{tbl}]")
            al = cur.fetchone()[0] or 0
            sz = f"{mb/1024:.1f} GB" if mb and mb>=1024 else f"{mb:.0f} MB"
            print(f"{ds:13} {tbl:14} {c:17} {int(rows):12,} {sz:>10} {al:8.1f}")
    except Exception as e:
        print(f"{ds:13} {tbl:14} {'':17} ERROR {str(e)[:50]}")
