#!/usr/bin/env python3
"""
build_data_features_mss.py -- the SQL Server counterpart of build_data_features.py.

Same features, same sample size, same definitions; only the engine differs. We regenerate
rather than reuse the PostgreSQL profile because those values feed BOTH the LLM card and
the tree's features, and they are not interchangeable: measured on SQL Server, BIRD's mean
column length is 306.6 characters against the PostgreSQL profile's 856.3.

Differences forced by the dialect, all noted so the two profiles stay comparable:
  * reltuples            : sys.partitions (exact) rather than pg_class (an estimate)
  * n_distinct, null_frac: computed on the SAMPLE and scaled, because SQL Server has no
                           pg_stats equivalent that is cheap to read for an arbitrary
                           column. The PostgreSQL side used planner estimates, so neither
                           is exact; both are a profile, not ground truth.
  * sampling             : TABLESAMPLE (n ROWS), falling back to TOP n
  * selectivity          : REGEXP_LIKE is a PREDICATE on SQL Server, so the average is
                           written AVG(CASE WHEN REGEXP_LIKE(..) THEN 1.0 ELSE 0.0 END)

Outputs:
  data/gate/column_data_features.csv      keyed by (dataset, qid)
  data/gate/column_profiles.json   per-column stats
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
_OLD_INST = "harness/instantiated_v2"  # where INST pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, math, time
from collections import Counter
import pyodbc

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
csv.field_size_limit(2**31 - 1)
INST = _layout.virtual(_OLD_INST)
DATASETS = ["prosite", "bird", "webpages", "dsb", "tpcds",
            "enron", "dblp", "us_acc", "imdb", "tpch"]
# dataset -> SQL Server database (the names differ from the PostgreSQL ones)
DB = {"bird": "bird", "dblp": "dblp", "dsb": "dsb_10gb", "enron": "enron", "imdb": "imdb",
      "prosite": "prosite", "tpcds": "tpc_ds_10gb", "tpch": "tpch_10gb",
      "us_acc": "us_acc", "webpages": "webpages"}
BASE = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE='))
N_SAMPLE, MAXLEN = 5000, 4000
METACHARS = set(".*+?[](){}|^$\\")


def _trigrams(s):
    s = s or ""
    return {s[i:i + 3] for i in range(len(s) - 2)}


def _literal_frags(regex):
    out, cur = [], []
    for ch in (regex or ""):
        if ch in METACHARS:
            if len(cur) >= 2: out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if len(cur) >= 2: out.append("".join(cur))
    return out


def profile_column(cur, tbl, col):
    cur.execute(f"""SELECT SUM(p.rows) FROM sys.partitions p
                    WHERE p.object_id=OBJECT_ID('{tbl}') AND p.index_id IN (0,1)""")
    reltuples = float(cur.fetchone()[0] or 0)
    try:
        cur.execute(f"SELECT TOP {N_SAMPLE} CAST([{col}] AS NVARCHAR(MAX)) FROM [{tbl}] "
                    f"TABLESAMPLE ({max(N_SAMPLE*3, 10000)} ROWS) WHERE [{col}] IS NOT NULL")
        raw = [r[0] for r in cur.fetchall()]
    except Exception:
        raw = []
    if len(raw) < min(N_SAMPLE, 1000):
        cur.execute(f"SELECT TOP {N_SAMPLE} CAST([{col}] AS NVARCHAR(MAX)) FROM [{tbl}] "
                    f"WHERE [{col}] IS NOT NULL")
        raw = [r[0] for r in cur.fetchall()]
    # Length and null stats come from EXACT full-table aggregates, not from `raw`.
    # The sample above uses TOP without ORDER BY, so it returns the first rows of the
    # sampled pages rather than a random subset. Where length correlates with physical
    # position that bias is large: bird.bird_text.content profiled 510.5 against a true
    # 306.6 (1.67x). These aggregates scan the column but are cheap even at 60M rows,
    # and col_avg_len is a model feature, so the exact value is worth the scan.
    cur.execute(f"SELECT COUNT_BIG(*), COUNT_BIG([{col}]), "
                f"AVG(CAST(DATALENGTH([{col}])/2.0 AS FLOAT)), "
                f"MAX(DATALENGTH([{col}])/2) FROM [{tbl}]")
    n_rows, n_nonnull, exact_avg, exact_max = cur.fetchone()
    trunc = [(s or "")[:MAXLEN] for s in raw]
    chars = Counter("".join(trunc[:3000]))
    total = sum(chars.values()) or 1
    entropy = -sum((c / total) * math.log2(c / total) for c in chars.values())
    tri = Counter()
    for s in trunc: tri.update(_trigrams(s))
    ntri = len(trunc) or 1
    trigram_freq = {t: c / ntri for t, c in tri.items()}
    # sample-based, then scaled to the table; the PostgreSQL side used planner estimates
    d_sample = len(set(raw)) or 1
    n_distinct = reltuples * (d_sample / max(len(raw), 1)) if raw else float("nan")
    null_frac = ((n_rows - n_nonnull) / float(n_rows)) if n_rows else 0.0
    prof = dict(reltuples=reltuples,
                avg_len=float(exact_avg or 0.0), max_len=int(exact_max or 0),
                alphabet=len(chars), char_entropy=entropy, n_distinct=float(n_distinct),
                null_frac=float(null_frac), n_sample=len(trunc))
    return prof, trigram_freq, trunc, ntri


def main():
    out_rows, col_profiles = [], {}
    for ds in DATASETS:
        inst = list(csv.DictReader(open(_loc(_OLD_INST, f"{ds}.csv"), encoding="utf-8")))
        cn = pyodbc.connect(BASE + DB[ds], timeout=60); cn.timeout = 1800
        cur = cn.cursor()
        bycol = {}
        for r in inst: bycol.setdefault((r["table"], r["column"]), []).append(r)
        t0 = time.time()
        for (tbl, col), qrows in bycol.items():
            prof, trigram_freq, trunc, ntri = profile_column(cur, tbl, col)
            col_profiles[f"{ds}.{tbl}.{col}"] = prof
            cur.execute("IF OBJECT_ID('tempdb..#ms') IS NOT NULL DROP TABLE #ms")
            cur.execute("CREATE TABLE #ms(s NVARCHAR(MAX) COLLATE Latin1_General_100_BIN2)")
            cur.fast_executemany = True
            # NVARCHAR(MAX): without setinputsizes the driver infers a 255-char buffer and
            # fast_executemany raises "String data, right truncation".
            cur.setinputsizes([(pyodbc.SQL_WVARCHAR, 0, 0)])
            cur.executemany("INSERT INTO #ms(s) VALUES (?)", [(s,) for s in trunc])
            cur.setinputsizes(None)
            cn.commit()
            for r in qrows:
                pat = r["inst_regex"]; lit = pat.replace("'", "''")
                try:
                    cur.execute("SELECT AVG(CASE WHEN REGEXP_LIKE(s, ?) THEN 1.0 ELSE 0.0 END) FROM #ms", pat)
                    sel = cur.fetchone()[0]
                    sel = float(sel) if sel is not None else None
                except Exception:
                    sel = None
                ptris = set()
                for frag in _literal_frags(pat): ptris |= _trigrams(frag)
                freqs = [trigram_freq.get(t, 1.0 / ntri) for t in ptris] or [1.0 / ntri]
                out_rows.append(dict(
                    dataset=ds, qid=r["qid"],
                    sample_regex_sel=(sel if sel is not None else ""),
                    min_trigram_freq=min(freqs), mean_trigram_freq=sum(freqs) / len(freqs),
                    n_pattern_trigrams=len(ptris),
                    col_avg_len=prof["avg_len"], col_max_len=prof["max_len"],
                    col_alphabet=prof["alphabet"], col_char_entropy=prof["char_entropy"],
                    col_reltuples=prof["reltuples"], col_n_distinct=prof["n_distinct"],
                    col_null_frac=prof["null_frac"]))
            cn.commit()
        cur.close(); cn.close()
        print(f"  {ds:10s} {len(inst)} queries, {len(bycol)} columns  ({time.time()-t0:.1f}s)", flush=True)
    keys = list(out_rows[0].keys())
    with open(_loc(_OLD_HERE, "data_features_mss.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=keys); w.writeheader(); w.writerows(out_rows)
    json.dump(col_profiles, open(_loc(_OLD_HERE, "column_profiles_mss.json"), "w"), indent=2)
    print(f"\nwrote data_features_mss.csv ({len(out_rows)} rows) + column_profiles_mss.json "
          f"({len(col_profiles)} columns)")


if __name__ == "__main__":
    main()
