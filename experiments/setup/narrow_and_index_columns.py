#!/usr/bin/env python3
"""Bound the NVARCHAR(MAX) target columns whose data fits an index key, and index them.

Seven of the ten datasets had no indexable target column, which the paper's analysis of the index reports as a property
of the engine. It is really a property of the MIGRATION: migrate.py maps PostgreSQL `text`,
which carries no declared length, to NVARCHAR(MAX), and a large-object type cannot be an
index key whatever its contents. Five of those columns hold values far shorter than the
1,700-byte (850 NVARCHAR character) key limit, so they can be declared bounded and indexed
without touching a single value.

The other five are genuinely long -- enron.body, webpages.content, prosite.sequence,
bird.content and dblp.authors all have rows past 850 characters -- and stay MAX.

Each column is checked before and after: row count, non-null count and total character
length must be identical, and a sample of values must round-trip unchanged.

  python3 experiments/setup/narrow_and_index_columns.py            # report only
  python3 experiments/setup/narrow_and_index_columns.py --apply
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
import os, sys, time, json, argparse, pyodbc

HERE = os.path.dirname(os.path.abspath(__file__))
B = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE='))
COLL = "Latin1_General_100_BIN2"
KEY_CHARS = 850                      # 1,700-byte nonclustered key limit / 2 bytes per char

# (db, table, column, new length). Each length is the measured maximum rounded up, leaving
# headroom while staying inside the key limit.
TARGETS = [("enron", "emails", "subject", 300),
           ("dblp", "dblp_large", "title", 700),
           ("us_acc", "us_accidents", "description", 700),
           ("imdb", "title_basics", "primarytitle", 500),
           ("imdb", "name_basics", "primaryname", 150)]


def fingerprint(cur, tbl, col):
    cur.execute(f"SELECT COUNT(*), COUNT([{col}]), SUM(CAST(DATALENGTH([{col}]) AS BIGINT)/2), "
                f"MAX(DATALENGTH([{col}])/2) FROM [{tbl}]")
    n, nn, tot, mx = cur.fetchone()
    cur.execute(f"SELECT TOP 5 [{col}] FROM [{tbl}] WHERE [{col}] IS NOT NULL ORDER BY [{col}]")
    sample = [r[0] for r in cur.fetchall()]
    return dict(rows=int(n), non_null=int(nn), total_chars=int(tot or 0), max_chars=int(mx or 0)), sample


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    out = []
    for db, tbl, col, newlen in TARGETS:
        cn = pyodbc.connect(B + db, timeout=7200, autocommit=True); cur = cn.cursor()
        cur.execute("SELECT DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE FROM "
                    "INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME=? AND COLUMN_NAME=?", tbl, col)
        dt, ln, nullable = cur.fetchone()
        before, sample_before = fingerprint(cur, tbl, col)
        rec = dict(db=db, table=tbl, column=col, new_len=newlen, was=f"{dt}({'max' if ln == -1 else ln})",
                   before=before)
        if before["max_chars"] > KEY_CHARS or newlen > KEY_CHARS:
            rec["skipped"] = f"max {before['max_chars']} chars exceeds the {KEY_CHARS}-char key limit"
            print(f"{db}.{tbl}.{col}: SKIP ({rec['skipped']})"); out.append(rec); continue
        if before["max_chars"] > newlen:
            rec["skipped"] = f"max {before['max_chars']} chars exceeds the chosen NVARCHAR({newlen})"
            print(f"{db}.{tbl}.{col}: SKIP ({rec['skipped']})"); out.append(rec); continue
        print(f"{db}.{tbl}.{col}: {rec['was']} -> NVARCHAR({newlen}), {before['rows']:,} rows, "
              f"max {before['max_chars']} chars", flush=True)
        if not a.apply:
            out.append(rec); continue
        null_sql = "NULL" if nullable == "YES" else "NOT NULL"
        t0 = time.time()
        cur.execute(f"ALTER TABLE [{tbl}] ALTER COLUMN [{col}] NVARCHAR({newlen}) "
                    f"COLLATE {COLL} {null_sql}")
        rec["alter_s"] = round(time.time() - t0, 1)
        after, sample_after = fingerprint(cur, tbl, col)
        rec["after"] = after
        rec["data_identical"] = (after == before and sample_after == sample_before)
        if not rec["data_identical"]:
            print(f"   *** DATA CHANGED: {before} -> {after}"); out.append(rec); continue
        idx = f"ix_{tbl}_{col}"
        t0 = time.time()
        try:
            cur.execute(f"CREATE NONCLUSTERED INDEX [{idx}] ON [{tbl}]([{col}])")
            rec["index"] = idx; rec["index_s"] = round(time.time() - t0, 1)
            print(f"   altered in {rec['alter_s']}s, built {idx} in {rec['index_s']}s, "
                  f"data identical", flush=True)
        except Exception as e:
            rec["index_error"] = str(e).splitlines()[0][:120]
            print(f"   altered in {rec['alter_s']}s but index FAILED: {rec['index_error']}", flush=True)
        out.append(rec)
    json.dump(out, open(_loc(_OLD_HERE, "narrow_maxcols.json"), "w"), indent=1, default=str)
    print("\nwrote narrow_maxcols.json" + ("" if a.apply else "   (report only; pass --apply)"))


if __name__ == "__main__":
    main()
