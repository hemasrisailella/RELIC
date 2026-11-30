#!/usr/bin/env python3
"""Rows of the paper's estimate table (tab:ninepct): for queries of the workload that match
from no row to most of the table, the actual row count against the optimizer's estimate for
the REGEXP original and for its complete LIKE rewrite.

Offline: reads the final campaign (data/campaign) -- the true row count (orig_rows;
every rewrite returns the same rows) and StatementEstRows of the stored plans orig_free and
rw_free, as probe 37 does -- and the table sizes of probe 09.

Selection, so the rows are typical rather than chosen for a good LIKE estimate: one query per
dataset, each dataset assigned one band of match fraction (ASSIGN, spreading the ten from no
match to over half the table); within that (dataset, band) cell, among complete rewrites whose
pattern has at most 18 characters (to fit the table), the query with the median LIKE q-error
(q = max(e,a)/min(e,a), both floored at 1 row; lower median on an even count).

  python3 experiments/optimizer_probes/38_estimate_table.py       # writes estimate_table.json

--live DIR: take the estimates instead from a compile-only snapshot of every query (41_stats_fullscan_plans.py
--out DIR), i.e. under the statistics in place when it was taken -- estimates_live/, compiled on
2026-11-28 after every statistics object on a target column was rebuilt with a full scan. The stored-plan
version of the table is kept as estimate_table_stored.json.
  python3 experiments/optimizer_probes/38_estimate_table.py --live estimates_live
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, glob, json, re
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE)
RES = _loc(_OLD_SS, "campaign_final")
csv.field_size_limit(sys.maxsize)

BANDS = {"0": (-1, 0), "(0,0.01]": (0, 0.01), "(0.01,0.1]": (0.01, 0.1), "(0.1,1]": (0.1, 1),
         "(1,10]": (1, 10), "(10,50]": (10, 50), "(50,100]": (50, 100)}
ASSIGN = [("tpch", "0"), ("imdb", "(0,0.01]"), ("enron", "(0.01,0.1]"), ("dsb", "(0.1,1]"),
          ("prosite", "(1,10]"), ("dblp", "(1,10]"), ("tpcds", "(10,50]"), ("webpages", "(10,50]"),
          ("bird", "(50,100]"), ("us_acc", "(50,100]")]
MAXLEN = 18
ER = re.compile(r'<StmtSimple [^>]*?StatementEstRows="([\d.eE+-]+)"')
ST = re.compile(r'StatementText="([^"]*)"')


def q(e, a):
    e, a = max(e, 1.0), max(a, 1.0); return max(e, a) / min(e, a)


def live_recs(d, meta, sizes):
    recs = []
    for f in glob.glob(os.path.join(d, "*.jsonl")):
        for line in open(f, encoding="utf-8"):
            x = json.loads(line); r = meta.get(x["qid"])
            if not r or r["status"] != "complete" or x.get("status") != "complete" or "rw" not in x or "error" in x:
                continue
            n = sizes[(r["dataset"], r["table"])]; a = int(r["orig_rows"])
            eo, er = x["orig"]["rows"], x["rw"]["rows"]
            recs.append(dict(qid=x["qid"], dataset=r["dataset"], table=r["table"], column=r["column"], pattern=r["inst_regex"],
                             rows=n, actual=a, regex_est=eo, like_est=er, q_like=q(er, a), q_regex=q(eo, a)))
    return recs


def main():
    live = sys.argv[sys.argv.index("--live") + 1] if "--live" in sys.argv else None
    sizes = {(t["dataset"], t["table"]): t["rows"] for t in json.load(open(_loc(_OLD_HERE, "mssql_table_sizes.json")))}
    meta = {}
    for f in glob.glob(os.path.join(RES, "*.csv")):
        for r in csv.DictReader(open(f, encoding="utf-8")):
            meta[r["qid"]] = r
    recs = live_recs(_loc(_OLD_HERE, live), meta, sizes) if live else []
    for f in ([] if live else glob.glob(os.path.join(RES, "plans", "*.jsonl"))):
        for line in open(f, encoding="utf-8"):
            d = json.loads(line); r = meta.get(d["qid"]); p = d["plans"]
            if not r or r["status"] != "complete" or "orig_free" not in p or "rw_free" not in p:
                continue
            eo, er = ER.search(p["orig_free"]), ER.search(p["rw_free"])
            if not (eo and er):
                continue
            n = sizes[(r["dataset"], r["table"])]; a = int(r["orig_rows"])
            assert r["rw_rows"] == r["orig_rows"], d["qid"]
            recs.append(dict(qid=d["qid"], dataset=r["dataset"], table=r["table"], column=r["column"],
                             pattern=r["inst_regex"], rows=n, actual=a, regex_est=float(eo[1]), like_est=float(er[1]),
                             q_like=q(float(er[1]), a), q_regex=q(float(eo[1]), a),
                             orig_stmt=ST.search(p["orig_free"])[1], rw_stmt=ST.search(p["rw_free"])[1]))
    out = []
    for ds, band in ASSIGN:
        lo, hi = BANDS[band]
        cell = [x for x in recs if x["dataset"] == ds and len(x["pattern"]) <= MAXLEN
                and (x["actual"] == 0 if hi == 0 else lo < 100 * x["actual"] / x["rows"] <= hi)]
        cell.sort(key=lambda x: (x["q_like"], x["qid"]))
        pick = dict(cell[(len(cell) - 1) // 2], band=band, cell_n=len(cell))
        out.append(pick)
        print(f"{ds:8} {band:11} of {len(cell):4}: {pick['qid']:13} {pick['table']}.{pick['column']:24} {pick['pattern']!r:22} "
              f"rows={pick['rows']:>10,} actual={pick['actual']:>10,} regex={pick['regex_est']:>12,.0f} like={pick['like_est']:>12,.0f}")
    for x in out:
        x["regex_disp"], x["like_disp"] = int(x["regex_est"] + 0.5), int(x["like_est"] + 0.5)
    w = dict(n=len(recs), like_closer=sum(x["q_like"] < x["q_regex"] for x in recs),
             regex_closer=sum(x["q_regex"] < x["q_like"] for x in recs),
             like_within2=sum(x["q_like"] <= 2 for x in recs), regex_within2=sum(x["q_regex"] <= 2 for x in recs),
             regex_always_9pct=all(abs(x["regex_est"] / x["rows"] - 0.09) < 1e-4 for x in recs))
    print("workload (complete rewrites):", w)
    json.dump(dict(rule=__doc__.split("Selection,")[1].split("python3")[0].strip(), rows=out, workload=w,
                   source=(f"compile-only snapshot {live}" if live else "stored plans of the timed queries")),
              open(_loc(_OLD_HERE, "estimate_table.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
