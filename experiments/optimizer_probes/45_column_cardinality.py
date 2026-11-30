#!/usr/bin/env python3
"""Column cardinality as SQL Server's own statistics give it, against the gate's sampled estimate.
Read-only: catalog views and DBCC SHOW_STATISTICS only, nothing is scanned.

For each target column: the table's rows (sys.partitions), and from the statistics object whose
leading column it is (an index's if there is one, else the auto-created one) the rows sampled,
the histogram steps and the density vector's "All density", whose inverse is the engine's count
of distinct values. The gate's feature col_n_distinct (data/gate/column_profiles.json) is the
distinct count of a 5,000-value page sample scaled linearly to the table.

--only restricts it to some datasets:
  python3 experiments/optimizer_probes/45_column_cardinality.py [--only bird,us_acc,imdb] [--out F]
  -> optimizer_probes/column_cardinality[_<host>].json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
import os, sys, json, argparse, socket
import pyodbc
HERE = os.path.dirname(os.path.abspath(__file__))
CS = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;'))
COLS = [("prosite", "prosite", "protein_seq", "sequence"), ("bird", "bird", "bird_text", "content"),
        ("webpages", "webpages", "pages", "content"), ("dsb", "dsb_10gb", "item", "i_item_desc"),
        ("tpcds", "tpc_ds_10gb", "item", "i_item_desc"), ("tpcds", "tpc_ds_10gb", "customer", "c_last_name"),
        ("tpcds", "tpc_ds_10gb", "item", "i_product_name"), ("tpcds", "tpc_ds_10gb", "customer", "c_email_address"),
        ("enron", "enron", "emails", "subject"),
        ("dblp", "dblp", "dblp_large", "title"),
        ("us_acc", "us_acc", "us_accidents", "description"), ("imdb", "imdb", "title_basics", "primarytitle"),
        ("imdb", "imdb", "name_basics", "primaryname"), ("tpch", "tpch_10gb", "lineitem", "l_comment"),
        ("tpch", "tpch_10gb", "orders", "o_comment"),
        ("tpch", "tpch_10gb", "customer", "c_phone"), ("tpch", "tpch_10gb", "part", "p_name")]   # the campaign's 17 columns
ap = argparse.ArgumentParser(); ap.add_argument("--only", default=""); ap.add_argument("--out", default="")
a = ap.parse_args()
only = set(x for x in a.only.split(",") if x)
out = []
for ds, db, tbl, col in COLS:
    if only and ds not in only:
        continue
    cn = pyodbc.connect(CS + f"DATABASE={db};", autocommit=True); cur = cn.cursor()
    cur.execute("select sum(rows) from sys.partitions where object_id = object_id(?) and index_id in (0, 1)", tbl)
    rows = int(cur.fetchone()[0])
    cur.execute("""
        select top 1 s.name, s.auto_created, case when i.index_id is null then 0 else 1 end
        from sys.stats s join sys.stats_columns sc on sc.object_id = s.object_id and sc.stats_id = s.stats_id and sc.stats_column_id = 1
        join sys.columns c on c.object_id = sc.object_id and c.column_id = sc.column_id
        left join sys.indexes i on i.object_id = s.object_id and i.index_id = s.stats_id
        where s.object_id = object_id(?) and c.name = ?
        order by case when i.index_id is null then 1 else 0 end, s.stats_id""", tbl, col)
    r = cur.fetchone()
    rec = dict(dataset=ds, table=tbl, column=col, table_rows=rows, host=socket.gethostname())
    if r:
        name = r[0]; rec.update(stats=name, auto_created=bool(r[1]), index_stats=bool(r[2]))
        cur.execute("select rows, rows_sampled, steps, convert(varchar(19), last_updated, 120) "
                    "from sys.stats s cross apply sys.dm_db_stats_properties(s.object_id, s.stats_id) "
                    "where s.object_id = object_id(?) and s.name = ?", tbl, name)
        p = cur.fetchone(); rec.update(stats_rows=int(p[0]), rows_sampled=int(p[1]), steps=int(p[2]), last_updated=p[3])
        cur.execute(f"DBCC SHOW_STATISTICS ('{tbl}', '{name}') WITH DENSITY_VECTOR, NO_INFOMSGS")
        dv = cur.fetchall()                                # (All density, Average Length, Columns)
        first = next(x for x in dv if x[2].strip("[] ").lower() == col.lower())
        rec.update(all_density=float(first[0]), avg_key_len=float(first[1]),
                   distinct_stats=round(1.0 / float(first[0])) if float(first[0]) > 0 else None)
    out.append(rec); cn.close()
    print(rec, flush=True)
path = a.out or _loc(_OLD_HERE, f"column_cardinality_{socket.gethostname()}.json")
json.dump(out, open(path, "w"), indent=1)
print("wrote", path)
