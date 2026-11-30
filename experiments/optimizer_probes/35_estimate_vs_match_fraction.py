#!/usr/bin/env python3
"""Is REGEXP_LIKE's 9% estimate the same whatever fraction of the table the pattern matches?
Compile-only, except the COUNTs of part (a).

 (a) tpch orders.o_comment: patterns whose true match fraction spans 0-100%, each compiled
     (SHOWPLAN_XML) for its estimate and counted for its true match fraction.
 (b) every original query of the final campaign (results_final, 10,000): its estimate, from
     SHOWPLAN, against the rows it actually returned (orig_rows), binned by match fraction.
Writes estimate_vs_match.json.      python3 experiments/optimizer_probes/35_estimate_vs_match_fraction.py"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
import os, sys, csv, json, glob, re, collections, pyodbc
HERE = os.path.dirname(os.path.abspath(__file__))
csv.field_size_limit(sys.maxsize)
CS = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE='))
conns = {}


def cur(db):
    if db not in conns:
        c = pyodbc.connect(CS + db, timeout=30, autocommit=True); c.timeout = 1800
        conns[db] = c.cursor()
    return conns[db]


def est(c, sql):
    c.execute("SET SHOWPLAN_XML ON")
    try:
        c.execute(sql); x = c.fetchone()[0]
        while c.nextset():
            pass
    finally:
        c.execute("SET SHOWPLAN_XML OFF")
    return float(re.search(r'StatementEstRows="([\d.eE+-]+)"', x).group(1))


def q(s):
    return "N'" + s.replace("'", "''") + "'"


out = {}
# ---------------- (a) ----------------
c = cur("tpch_10gb"); N = c.execute("SELECT COUNT_BIG(*) FROM orders").fetchone()[0]
PATS = [".", "e", "^[a-s]", "s ", "^[a-l]", "ly", "^[a-f]", "the", "^[a-c]", "slyly", "quickly",
        "furious", "^b", "pending", "ironic", "x", "q", "deposits.*requests", "^quickly", "zzzzzzzznotfound"]
rows = []
for p in PATS:
    e = est(c, f"SELECT * FROM orders WHERE REGEXP_LIKE(o_comment, {q(p)})")
    m = c.execute(f"SELECT COUNT_BIG(*) FROM orders WHERE REGEXP_LIKE(o_comment, {q(p)})").fetchone()[0]
    rows.append(dict(pattern=p, matches=m, true_pct=100 * m / N, est_rows=e, est_pct=100 * e / N))
    print(f"  {p:22} true {100*m/N:7.3f}%   estimate {e:>12,.0f} ({100*e/N:.3f}%)", flush=True)
out["orders"] = dict(rows=N, patterns=rows)

# ---------------- (b) ----------------
sizes = {(t["dataset"], t["table"]): t for t in json.load(open(_loc(_OLD_HERE, "mssql_table_sizes.json")))}
recs, bad = [], []
for f in sorted(glob.glob(_loc(_OLD_HERE, "..", "campaign_final", "*.csv"))):
    for r in csv.DictReader(open(f, encoding="utf-8")):
        t = sizes[(r["dataset"], r["table"])]
        try:
            e = est(cur(t["db"]), f"SELECT * FROM {r['table']} WHERE REGEXP_LIKE({r['column']}, {q(r['inst_regex'])})")
        except Exception as ex:
            bad.append((r["qid"], str(ex)[:100])); continue
        recs.append(dict(qid=r["qid"], dataset=r["dataset"], rows=t["rows"], true=int(r["orig_rows"]), est=e))
    print(f"  {os.path.basename(f)}: {len(recs)} compiled", flush=True)
BINS = [(0, 0, "0 (no match)"), (1e-12, 1, "(0, 1%]"), (1, 10, "(1, 10%]"), (10, 50, "(10, 50%]"),
        (50, 90, "(50, 90%]"), (90, 100, "(90, 100%]")]
summ = []
for lo, hi, lab in BINS:
    sel = [x for x in recs if (100 * x["true"] / x["rows"] == 0 if hi == 0 else lo < 100 * x["true"] / x["rows"] <= hi)]
    if not sel:
        summ.append(dict(bin=lab, n=0)); continue
    ep = collections.Counter(round(100 * x["est"] / x["rows"], 3) for x in sel)
    summ.append(dict(bin=lab, n=len(sel), est_pct_values=ep.most_common(3),
                     true_pct_min=min(100 * x["true"] / x["rows"] for x in sel),
                     true_pct_max=max(100 * x["true"] / x["rows"] for x in sel)))
    print(f"  {lab:14} n={len(sel):5}  estimate % values {ep.most_common(3)}", flush=True)
out["workload"] = dict(n=len(recs), failed=bad, bins=summ,
                       all_est_pct=collections.Counter(round(100 * x["est"] / x["rows"], 3) for x in recs).most_common(5))
print("all:", out["workload"]["all_est_pct"], "failed:", len(bad))
json.dump(out, open(_loc(_OLD_HERE, "estimate_vs_match.json"), "w"), indent=1)
