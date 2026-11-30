#!/usr/bin/env python3
"""Which of the workload's 17 target columns hold characters outside the BMP? A full, read-only count per column of
the rows containing a high surrogate (one LIKE over NCHAR(0xD800)-NCHAR(0xDBFF) under the column's binary collation),
on a server holding every database.
  python3 experiments/optimizer_probes/50_supplementary_audit.py   -> optimizer_probes/supplementary_audit.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
import os, sys, json, time
HERE = os.path.dirname(os.path.abspath(__file__)); pass
import harness as M
COLS = [("prosite", "prosite", "protein_seq", "sequence"), ("bird", "bird", "bird_text", "content"),
        ("webpages", "webpages", "pages", "content"), ("dsb", "dsb_10gb", "item", "i_item_desc"),
        ("tpcds", "tpc_ds_10gb", "item", "i_item_desc"), ("tpcds", "tpc_ds_10gb", "customer", "c_last_name"),
        ("tpcds", "tpc_ds_10gb", "item", "i_product_name"), ("tpcds", "tpc_ds_10gb", "customer", "c_email_address"),
        ("enron", "enron", "emails", "subject"), ("dblp", "dblp", "dblp_large", "title"),
        ("us_acc", "us_acc", "us_accidents", "description"), ("imdb", "imdb", "title_basics", "primarytitle"),
        ("imdb", "imdb", "name_basics", "primaryname"), ("tpch", "tpch_10gb", "lineitem", "l_comment"),
        ("tpch", "tpch_10gb", "orders", "o_comment"), ("tpch", "tpch_10gb", "customer", "c_phone"), ("tpch", "tpch_10gb", "part", "p_name")]
out = []
for ds, db, t, c in COLS:
    con, cur = M.connect(db); t0 = time.time()
    cur.execute(f"SELECT COUNT_BIG(*), SUM(CASE WHEN [{c}] LIKE N'%[' + NCHAR(0xD800) + N'-' + NCHAR(0xDBFF) + N']%' THEN 1 ELSE 0 END) FROM [{t}]")
    n, s = cur.fetchone(); con.close()
    out.append(dict(dataset=ds, table=t, column=c, rows=int(n), supplementary_rows=int(s or 0), seconds=round(time.time() - t0, 1)))
    print(out[-1], flush=True)
json.dump(out, open(_loc(_OLD_HERE, "supplementary_audit.json"), "w"), indent=1)
print("AUDIT DONE")
