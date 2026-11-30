#!/usr/bin/env python3
"""Differential test of the bracket-class translation against the engine itself.

For every library pattern, run the original REGEXP_LIKE and the Stage-1 rewrite over the
same strings and compare the row sets. The corpus mixes real values sampled from several
target columns with adversarial strings that exercise exactly what bracket classes make
newly reachable: literal '[', ']', '^', '-', '%', '_', backslash, newlines, and case.

This checks the emitted SQL against RE2's real behaviour, which is stronger than checking
it against a model of RE2.

  python3 experiments/optimizer_probes/18_bracket_equivalence.py [--limit N]
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, argparse, pyodbc
HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(os.path.dirname(HERE))
pass
csv.field_size_limit(sys.maxsize)
from relic import translate as rt
from relic.classify import classify
from tsql_compat import nprefix          # N-prefix EVERY literal: the server collation is a
                                         # non-Unicode codepage, so an unprefixed literal
                                         # loses every non-ASCII character to '?' -- which
                                         # silently rewrites the pattern being tested.

B = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE='))
SRC = [("tpch_10gb", "orders", "o_comment", 4000), ("enron", "emails", "subject", 4000),
       ("prosite", "protein_seq", "sequence", 2000), ("imdb", "title_basics", "primarytitle", 4000),
       ("tpc_ds_10gb", "customer", "c_email_address", 2000)]
ADVERSARIAL = ["a[b", "a]b", "a^b", "a-b", "a%b", "a_b", "a\\b", "[abc]", "[^abc]", "a[]b",
               "ABC", "abc", "AbC", "123", "a1b2c3", "", " ", "--", "^^", "[[]]",
               "x\ny", "x\r\ny", "x\ty", "quickly", "QUICKLY", "a.b", "a..b", "]", "[", "^", "-"]


def build_corpus(cur):
    cur.execute("IF OBJECT_ID('tempdb..##rxcorpus') IS NOT NULL DROP TABLE ##rxcorpus")
    cur.execute("CREATE TABLE ##rxcorpus (id INT IDENTITY PRIMARY KEY, "
                "c NVARCHAR(400) COLLATE Latin1_General_100_BIN2)")
    vals = list(ADVERSARIAL)
    for db, tbl, col, n in SRC:
        c2 = pyodbc.connect(B + db, timeout=60).cursor()
        c2.execute(f"SELECT TOP {n} LEFT(CAST([{col}] AS NVARCHAR(400)), 400) FROM [{tbl}] "
                   f"WHERE [{col}] IS NOT NULL ORDER BY (SELECT NULL)")
        vals += [r[0] for r in c2.fetchall() if r[0] is not None]
    cur.fast_executemany = True
    cur.executemany("INSERT INTO ##rxcorpus (c) VALUES (?)", [(v,) for v in vals])
    cur.execute("SELECT COUNT(*) FROM ##rxcorpus")
    return cur.fetchone()[0]


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    cn = pyodbc.connect(B + "tempdb", timeout=120, autocommit=True); cur = cn.cursor()
    n = build_corpus(cur)
    print(f"corpus: {n:,} strings ({len(ADVERSARIAL)} adversarial + real column samples)", flush=True)
    rows = list(csv.DictReader(open(_loc(_OLD_PROJ, "pattern_library",
                                                 "pattern_library_v2.csv"), encoding="utf-8")))
    if a.limit:
        rows = rows[: a.limit]
    t1, t2 = rt._ENGINE.set("sqlserver"), rt._COL_NEWLINE.set(True)
    agree = diff = err = 0
    bad, stats = [], {"complete": 0, "partial": 0, "other": 0}
    for i, r in enumerate(rows, 1):
        pat = r["regex"]
        try:
            sql, st, form = classify(pat, "c")
        except Exception as e:
            err += 1; bad.append((r["pattern_id"], "classify", str(e)[:60])); continue
        stats[st if st in stats else "other"] += 1
        try:
            cur.execute("SELECT COUNT(*) FROM ##rxcorpus WHERE REGEXP_LIKE(c, ?)", pat)
            a_rows = cur.fetchone()[0]
            cur.execute(f"SELECT COUNT(*) FROM ##rxcorpus WHERE {nprefix(sql)}")
            b_rows = cur.fetchone()[0]
        except Exception as e:
            err += 1; bad.append((r["pattern_id"], "exec", str(e).split("SQL Server]")[-1][:70])); continue
        if a_rows == b_rows:
            agree += 1
        else:
            diff += 1
            bad.append((r["pattern_id"], f"regex={a_rows} rewrite={b_rows}", (pat[:40], sql[:70])))
        if i % 200 == 0:
            print(f"  ... {i}/{len(rows)}  agree {agree}  differ {diff}  err {err}", flush=True)
    rt._ENGINE.reset(t1); rt._COL_NEWLINE.reset(t2)
    print(f"\n{len(rows)} patterns: agree {agree}, DIFFER {diff}, errors {err}")
    print(f"  Stage-1 status: {stats}")
    for b in bad[:15]:
        print("   ", b)
    json.dump({"corpus": n, "patterns": len(rows), "agree": agree, "differ": diff,
               "errors": err, "status": stats, "failures": bad[:200]},
              open(_loc(_OLD_HERE, "mssql_bracket_equivalence.json"), "w"), indent=1)
    print("wrote mssql_bracket_equivalence.json")


if __name__ == "__main__":
    main()
