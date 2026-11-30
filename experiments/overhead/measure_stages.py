#!/usr/bin/env python3
"""Per-query overhead of RELIC's Stages 1-4: the time from a REGEXP query's text to the SQL
that runs (the rewrite, or the original where the gate declines). Nothing is executed:
Stage 2 and Stage 3 only compile (SET SHOWPLAN_XML), so no query of the workload runs.

  Stage 1  conversion             Stage1Converter.convert                (Python, no server)
  Stage 2  ordering / form choice Stage2Optimizer.optimize               (compiles only)
  Stage 3  plans + features       compile the original and the deployed rewrite in the
                                  campaign's form, digest both plans (plan_digest_mss), and
                                  build the paper's gate features exactly as
                                  experiments/gate/gate_features.py does (regex structure, verdict, Stage 2
                                  mechanism, column profile, sampled selectivity, trigrams)
  Stage 4  gate                   XGBoost (the paper's settings) on that one feature row

Not timed: training the gate (done once at start, from data/gate/features.parquet, the
features the paper's model is trained on) and opening connections. Timed once per COLUMN,
separately: the column profile (build_data_features_mss.profile_column: cardinality, a
5,000-value sample and its statistics) and the gate's 5,000-value sample with its trigram
table, both read afresh from the table. Per-query features use the cached samples of
data/gate/column_samples so that they equal the training features (checked: --check-features).

  --budget S   Stage 1's wall-clock budget per pattern (default 0: OFF)
  --cap K      expansion width cap: at most K paths in a complete rewrite and K alternatives in
               the branch split (the converter's own two bounds, normally 10,000 and 4,096);
               past it the converter falls back as it always does (single-predicate prefilter)

  python3 experiments/overhead/measure_stages.py --out data/overhead/uncapped [--limit 2] [--cap 4]
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, time, argparse, re, math
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(sys.maxsize)
import numpy as np, pandas as pd
import run_campaign as RC
import harness as M
from harness_statements import build_assign_any
from tsql_compat import nprefix
from relic import translate as _rt
from relic import stage1_convert as _s1
from relic.stage1_convert import Stage1Converter
from relic.stage2_optimize import Stage2Optimizer
from relic.engines import make_engine
from relic.config import engine_creds
import gate_features as G
import relic.plan_digest as PD
import build_column_profiles as BDF
from build_pattern_library import analyze, complexity_of
import re2

CAMP = _loc(_OLD_HERE, "campaign_final")
DATASETS = ["bird", "dblp", "dsb", "enron", "imdb", "prosite", "tpcds", "tpch", "us_acc", "webpages"]
FIELDS = ["qid", "dataset", "table", "column", "status", "mechanism", "like_terms", "matches_campaign",
          "stage1_s", "stage2_s", "s3_compile_orig_s", "s3_compile_rw_s", "s3_features_s", "stage4_s",
          "compile_ms_orig", "compile_ms_rw", "p_not_slower", "s1_query", "rewrite", "error"]


def showplan(cur, sql):
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); docs = []
        while True:
            if cur.description:
                docs += [str(r[0]) for r in cur.fetchall() if r and r[0]]
            if not cur.nextset():
                break
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    return next(d for d in docs if 'StatementType="SELECT"' in d)


def attr(x, name):
    m = re.search(rf'<QueryPlan[^>]*\b{name}="([^"]+)"', x or "")
    return m.group(1) if m else ""


def train_gate():
    """The paper's gate (experiments/gate/summarize_gate_baselines.py settings), fitted once on every query. Not timed."""
    from xgboost import XGBClassifier
    df = pd.read_parquet(G.OUT)
    X = G.matrix(df); y = (df["o"] / df["w"] >= G.TAU).astype(int).values
    t0 = time.time()
    m = XGBClassifier(n_estimators=400, max_depth=6, learning_rate=0.05, subsample=0.8,
                      colsample_bytree=0.8, min_child_weight=5, reg_lambda=1.0,
                      eval_metric="logloss", tree_method="hist", random_state=0, n_jobs=4)
    m.fit(X.values, y, sample_weight=G.balanced(y))
    m.set_params(n_jobs=1)                   # one query at a time, as on the per-query path
    print(f"gate trained on {len(y):,} queries, {X.shape[1]} features ({time.time() - t0:.1f}s, not timed)", flush=True)
    return m, list(X.columns), df.set_index("qid")


def features(r, rx, status, mech, like_terms, xo, xw, prof, samp, trif):
    """gate_full.build()'s feature dict for one query, from the plans compiled here."""
    f = {}
    a = analyze(rx)
    for k in ("length", "alternation_count", "charclass_count", "max_literal_run", "has_backref",
              "has_lookahead", "has_neg_class", "has_bounded_repeat", "anchored_start", "anchored_end"):
        f["lib_" + k] = float(a.get(k) or 0)
    f["lib_complexity_ord"] = {"simple": 0, "medium": 1, "complex": 2}.get(str(complexity_of(a, status)).lower(), 1)
    f["like_terms"] = float(like_terms)
    f["is_partial"] = 1.0 if status == "partial" else 0.0
    f["mechanism"] = mech or "none"
    p = prof[f"{r['dataset']}.{r['table']}.{r['column']}"]
    for k in ("reltuples", "avg_len", "max_len", "alphabet", "char_entropy", "n_distinct", "null_frac"):
        f["col_" + k] = G._num(p.get(k))
    try:
        cre = re2.compile(rx); f["sample_regex_sel"] = sum(1 for x in samp if cre.search(x)) / max(len(samp), 1)
    except Exception:
        f["sample_regex_sel"] = None
    tf, ntri = trif; pt = set()
    for frag in G._literal_frags(rx): pt |= G._trigrams(frag)
    fr = [tf.get(t, 1.0 / ntri) for t in pt] or [1.0 / ntri]
    f["min_trigram_freq"], f["mean_trigram_freq"] = min(fr), sum(fr) / len(fr)
    f["n_pattern_trigrams"] = float(len(pt))
    f.update(PD.pair_features(PD.digest(xo), PD.digest(xw)))
    return f


def vector(f, cols):
    v = []
    for c in cols:
        if c.startswith("mech_"):
            v.append(1.0 if f.get("mechanism") == c[5:] else 0.0)
        else:
            x = f.get(c); v.append(np.nan if x is None else float(x))
    return np.array([v], dtype=float)


def column_once(ds, tbl, col):
    """One-time per-column cost, read afresh from the table: the profile and the gate's sample."""
    con, cur = M.connect(G.DB[ds]); out = {}
    t0 = time.perf_counter(); BDF.profile_column(cur, tbl, col); out["profile_s"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    raw = []
    try:
        cur.execute(f"SELECT TOP {G.N_SAMPLE} CAST([{col}] AS NVARCHAR(MAX)) FROM [{tbl}] "
                    f"TABLESAMPLE ({G.N_SAMPLE * 3} ROWS) WHERE [{col}] IS NOT NULL ORDER BY NEWID()")
        raw = [x[0] for x in cur.fetchall()]
    except Exception:
        pass
    if len(raw) < min(G.N_SAMPLE, 1000):
        cur.execute(f"SELECT TOP {G.N_SAMPLE} CAST([{col}] AS NVARCHAR(MAX)) FROM [{tbl}] "
                    f"WHERE [{col}] IS NOT NULL ORDER BY NEWID()")
        raw = [x[0] for x in cur.fetchall()]
    s = [(x or "")[:G.MAXLEN] for x in raw]
    tri = {}
    for x in s:
        for t in G._trigrams(x): tri[t] = tri.get(t, 0) + 1
    out["sample_s"] = time.perf_counter() - t0; out["sample_n"] = len(s)
    con.close()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--datasets", default=",".join(DATASETS))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--qids", default="", help="JSON list: time only these queries")
    ap.add_argument("--cap", type=int, default=0, help="expansion width cap (0: the converter's own bounds)")
    ap.add_argument("--budget", type=float, default=0.0, help="Stage 1 budget in s (0: off)")
    ap.add_argument("--columns", action="store_true", help="also time the one-time per-column profile")
    ap.add_argument("--stage1-only", action="store_true", help="cap sweep: Stage 1 for every query, no server work")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    _s1._CLASSIFY_TIMEOUT = a.budget                     # setitimer(..., 0) never fires: no budget
    if a.cap:
        _rt.set_branch_cap(a.cap)
        _rt._expand_alternatives.__defaults__ = (a.cap,) + _rt._expand_alternatives.__defaults__[1:]
    only = set(json.load(open(a.qids))) if a.qids else None
    model, cols, train_df = (None, None, None) if a.stage1_only else train_gate()
    prof = json.load(open(_loc(_OLD_PROJ, "modeling", "column_profiles_mss.json")))
    run_meta = dict(cap=a.cap or None, budget=a.budget, stage1_only=a.stage1_only, started=time.strftime("%F %T"))
    colstats = {}
    for ds in a.datasets.split(","):
        camp = [r for r in csv.DictReader(open(os.path.join(CAMP, f"{ds}.csv"), encoding="utf-8"))]
        camp = [r for r in camp if only is None or r["qid"] in only]
        if a.limit:
            camp = camp[:a.limit]
        if not camp:
            continue
        regime = "windex" if ds in RC.INDEXED else "woindex"; force = regime == "woindex"
        db = G.DB[ds]
        con, cur = M.connect(db)
        _e, _c = engine_creds("sqlserver"); eng = make_engine("sqlserver", _c); ec = eng.connect(db)
        s1 = Stage1Converter(min_len=1, engine="sqlserver")
        ntok = _rt.set_column_newline(True); etok = _rt._ENGINE.set("sqlserver")
        types, samples, trifs = {}, {}, {}
        path = os.path.join(a.out, f"{ds}.csv")
        fh = open(path, "w", newline="", encoding="utf-8")
        w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore"); w.writeheader()
        t_ds = time.time()
        try:
            for i, r in enumerate(camp, 1):
                tbl, col, pat = r["table"], r["column"], r["inst_regex"]; key = (ds, tbl, col)
                if key not in types:                     # per-column setup, outside the per-query path
                    types[key] = M.get_coltypes(cur, tbl)
                    s = [(x or "")[:G.MAXLEN] for x in G.sample_column(ds, tbl, col)]
                    tri = {}
                    for x in s:
                        for t in G._trigrams(x): tri[t] = tri.get(t, 0) + 1
                    samples[key] = s; trifs[key] = ({k: v / max(len(s), 1) for k, v in tri.items()}, max(len(s), 1))
                    if a.columns and key not in colstats:
                        colstats["%s.%s.%s" % key] = column_once(ds, tbl, col)
                oq = f"select * from {tbl} where regexp_like({col},N'{pat.replace(chr(39), chr(39) * 2)}')"
                rec = dict(qid=r["qid"], dataset=ds, table=tbl, column=col)
                try:
                    t0 = time.perf_counter(); c = s1.convert(oq); rec["stage1_s"] = time.perf_counter() - t0
                    rec["status"] = c.status; rec["s1_query"] = c.naive_query or ""
                    if a.stage1_only:
                        w.writerow(rec); continue
                    if c.status not in ("complete", "partial"):
                        rec["matches_campaign"] = str(c.status == r["status"]).lower()
                        w.writerow(rec); continue
                    _rt._ENGINE.set("sqlserver")
                    t0 = time.perf_counter()
                    o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
                    rec["stage2_s"] = time.perf_counter() - t0
                    _rt._ENGINE.set("sqlserver")
                    lt = len(re.findall(r"\bLIKE\b", o.optimized_query, re.I))
                    rec.update(mechanism=o.mechanism, like_terms=lt, rewrite=o.optimized_query)
                    rec["matches_campaign"] = str(c.status == r["status"] and o.mechanism == r["mechanism"]
                                                  and str(lt) == r["like_terms"]).lower()
                    so = nprefix(build_assign_any(oq, tbl, types[key], force))
                    sw = nprefix(build_assign_any(o.optimized_query, tbl, types[key], force))
                    t0 = time.perf_counter(); xo = showplan(cur, so); rec["s3_compile_orig_s"] = time.perf_counter() - t0
                    t0 = time.perf_counter(); xw = showplan(cur, sw); rec["s3_compile_rw_s"] = time.perf_counter() - t0
                    t0 = time.perf_counter()
                    f = features(r, pat, c.status, o.mechanism, lt, xo, xw, prof, samples[key], trifs[key])
                    rec["s3_features_s"] = time.perf_counter() - t0
                    t0 = time.perf_counter()
                    p = float(model.predict_proba(vector(f, cols))[0, 1])
                    rec["stage4_s"] = time.perf_counter() - t0
                    rec.update(p_not_slower=round(p, 5), compile_ms_orig=attr(xo, "CompileTime"),
                               compile_ms_rw=attr(xw, "CompileTime"))
                    if a.limit and r["qid"] in train_df.index:      # smoke run: features must equal training's
                        tr = vector(train_df.loc[r["qid"]].to_dict(), cols)[0]; me = vector(f, cols)[0]
                        diff = [cols[j] for j in range(len(cols)) if not (np.isnan(tr[j]) and np.isnan(me[j]))
                                and not (abs(tr[j] - me[j]) <= 1e-6 * max(1.0, abs(tr[j])))]
                        rec["error"] = ("feature diff: " + ",".join(diff[:6])) if diff else ""
                except Exception as e:
                    rec["error"] = (type(e).__name__ + ": " + str(e))[:200]
                w.writerow(rec); fh.flush()
                if i % 100 == 0 or a.limit:
                    print(f"  {ds} {i}/{len(camp)} {r['qid']} s1={rec.get('stage1_s', 0):.3f} s2={rec.get('stage2_s', 0) or 0:.3f} "
                          f"s3={(rec.get('s3_compile_orig_s') or 0) + (rec.get('s3_compile_rw_s') or 0) + (rec.get('s3_features_s') or 0):.3f} "
                          f"s4={rec.get('stage4_s', 0) or 0:.5f} match={rec.get('matches_campaign')} {rec.get('error') or ''}"[:220], flush=True)
        finally:
            fh.close(); _rt._COL_NEWLINE.reset(ntok); _rt._ENGINE.reset(etok); con.close()
        print(f"{ds}: {len(camp)} queries in {time.time() - t_ds:.0f}s", flush=True)
    run_meta["finished"] = time.strftime("%F %T"); run_meta["columns"] = colstats
    json.dump(run_meta, open(os.path.join(a.out, "run_meta.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
