#!/usr/bin/env python3
"""Stage 4 retrained on the re-measured SQL Server campaign (data/campaign).

Does a learned gate beat "always rewrite" on the new data? This rebuilds the five feature
groups of the paper's feature table from the new campaign and retrains XGBoost under the
paper's own protocol, then scores every policy in seconds of regret against a per-query
oracle.

  build  : one fresh 5,000-row sample per column (17 small reads), then per query
             regex structure   analyze() on the instantiated regex + LIKE terms as executed
             verdict           complete / partial
             estimated plan    plan_digest_mss.pair_features on orig_free / rw_free plans
             Stage 2 decision  mechanism
             column profile    column_profiles_mss.json (all 17 columns unchanged) + sampled
                               regex selectivity and trigram frequencies from the new sample
           Every value is known at compile time. The stored plans are actual plans, so the
           digest's invariance test is re-run on them before anything is trained.
  eval   : (exploratory; the paper's numbers come from experiments/gate/summarize_gate_baselines.py, whose label, class
           weights and threshold are TAU / balanced() / THRESHOLD below)

  python3 experiments/gate/gate_features.py build
  python3 experiments/gate/gate_features.py eval
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, glob, math, random, argparse, time
from collections import Counter
import numpy as np, pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(2**31 - 1)
# RELIC_RESULTS / RELIC_WARM: the merged campaign (experiments/campaign/merge_extension_remeasure.py); default the originals
RES = os.path.abspath(os.environ.get("RELIC_RESULTS", _loc(_OLD_PROJ, "sqlserver", "campaign_final")))
OUT = _loc(_OLD_HERE, "data_full.parquet")
SAMPLES = _loc(_OLD_HERE, "samples_full"); os.makedirs(SAMPLES, exist_ok=True)
DB = {"bird": "bird", "dblp": "dblp", "dsb": "dsb_10gb", "enron": "enron", "imdb": "imdb",
      "prosite": "prosite", "tpcds": "tpc_ds_10gb", "tpch": "tpch_10gb",
      "us_acc": "us_acc", "webpages": "webpages"}
BASE = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE='))
N_SAMPLE, MAXLEN, FLOOR = 5000, 4000, 0.001
METACHARS = set(".*+?[](){}|^$\\")
SEEDS = [42, 7, 123, 1, 2, 3, 4, 5, 6, 8]          # regret_lodo.py's seeds
# The gate's task (2026-11-24): catch the rewrites that run slower than the original.
# Label 1 = the rewrite is at least as fast (warm free-DOP speedup >= TAU = 1); the rare
# class (slower, 769 of 10,000) is up-weighted so both classes carry equal weight in
# training, and the rewrite is emitted iff P(not slower) >= THRESHOLD = 0.5. The earlier
# gate (label: speedup >= 1.5, unweighted, threshold 0.10) is pre_slowergate_backup/.
TAU = 1.0
THRESHOLD = 0.5


def balanced(y):
    """Training weights giving both classes the same total weight (slower rewrites are rare)."""
    n1, n0 = int((y == 1).sum()), int((y == 0).sum())
    return np.where(y == 0, n1 / max(n0, 1), 1.0)


def _num(v, d=None):
    try:
        x = float(v); return x if x == x and abs(x) != float("inf") else d
    except Exception:
        return d


WARM = os.path.abspath(os.environ.get("RELIC_WARM", _loc(_OLD_PROJ, "sqlserver", "campaign_final")))


def load_campaign():
    """Originals from the campaign; the rewrite's free-DOP time from the warm re-measurement
    (rwW_s) -- the campaign's rw_free was the rewrite's first, partly cold execution. Set
    RELIC_COLD_LABELS=1 to reproduce the earlier, cold-labelled run."""
    cold_labels = os.environ.get("RELIC_COLD_LABELS") == "1"
    rows = []
    for f in sorted(glob.glob(os.path.join(RES, "*.csv"))):
        ds = os.path.basename(f)[:-4]
        wf = os.path.join(WARM, f"{ds}.csv")
        warm = {} if cold_labels or not os.path.exists(wf) else \
            {x["qid"]: x for x in csv.DictReader(open(wf, encoding="utf-8"))}
        if not cold_labels and not warm:
            sys.exit(f"no warm re-measurement for {ds}; finish run_rw_warm.py or set RELIC_COLD_LABELS=1")
        for r in csv.DictReader(open(f, encoding="utf-8")):
            if r.get("error"): continue
            if not cold_labels:
                wr = warm.get(r["qid"])
                if wr is None: sys.exit(f"{r['qid']} missing from the warm re-measurement")
                r["rw_free_s"] = wr.get("rwW_s")
            o, w = _num(r["orig_free_s"]), _num(r["rw_free_s"])
            if o is None or w is None: continue
            r["_o"], r["_w"] = max(o, FLOOR), max(w, FLOOR)
            rows.append(r)
    return rows


def sample_column(ds, tbl, col):
    """5,000 random non-null values. ORDER BY NEWID() over the TABLESAMPLE result: the old
    builder took TOP n without ORDER BY, i.e. the first rows of the sampled pages."""
    p = os.path.join(SAMPLES, f"{ds}.{tbl}.{col}.json")
    if os.path.exists(p): return json.load(open(p))
    import pyodbc
    cn = pyodbc.connect(BASE + DB[ds], timeout=60); cn.timeout = 600; cur = cn.cursor()
    raw = []
    try:
        cur.execute(f"SELECT TOP {N_SAMPLE} CAST([{col}] AS NVARCHAR(MAX)) FROM [{tbl}] "
                    f"TABLESAMPLE ({N_SAMPLE * 3} ROWS) WHERE [{col}] IS NOT NULL ORDER BY NEWID()")
        raw = [x[0] for x in cur.fetchall()]
    except Exception:
        pass
    if len(raw) < min(N_SAMPLE, 1000):          # small tables: TABLESAMPLE returns too few
        cur.execute(f"SELECT TOP {N_SAMPLE} CAST([{col}] AS NVARCHAR(MAX)) FROM [{tbl}] "
                    f"WHERE [{col}] IS NOT NULL ORDER BY NEWID()")
        raw = [x[0] for x in cur.fetchall()]
    cn.close()
    json.dump(raw, open(p, "w"))
    return raw


def _trigrams(s):
    return {s[i:i + 3] for i in range(len(s) - 2)}


def _literal_frags(rx):
    out, cur = [], []
    for ch in rx or "":
        if ch in METACHARS:
            if len(cur) >= 2: out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if len(cur) >= 2: out.append("".join(cur))
    return out


def build():
    import re2
    import relic.plan_digest as PD
    from build_pattern_library import analyze, complexity_of
    rows = load_campaign()
    print(f"campaign rows: {len(rows)}", flush=True)
    prof = json.load(open(_loc(_OLD_HERE, "column_profiles_mss.json")))

    # ---- samples + per-column trigram tables ----------------------------------------
    cols = sorted({(r["dataset"], r["table"], r["column"]) for r in rows})
    samp, trif = {}, {}
    for ds, t, c in cols:
        t0 = time.time()
        s = [(x or "")[:MAXLEN] for x in sample_column(ds, t, c)]
        tri = Counter()
        for x in s: tri.update(_trigrams(x))
        samp[(ds, t, c)] = s
        trif[(ds, t, c)] = ({k: v / max(len(s), 1) for k, v in tri.items()}, max(len(s), 1))
        print(f"  sample {ds}.{t}.{c}: {len(s)} values ({time.time() - t0:.1f}s)", flush=True)

    # ---- plans -> digest features ---------------------------------------------------
    plans = {}
    for f in glob.glob(os.path.join(RES, "plans", "*.jsonl")):
        for line in open(f):
            try: d = json.loads(line)
            except Exception: continue
            plans[(d["dataset"], d["qid"])] = d["plans"]
    # leak guard: the digest must not change when runtime content is stripped
    rng = random.Random(0); probe = rng.sample(sorted(plans), 300); bad = 0
    for k in probe:
        for side in ("orig_free", "rw_free"):
            x = plans[k].get(side)
            if x and not PD.invariance_ok(x): bad += 1
    print(f"digest invariance on 600 new plans: {600 - bad}/600 identical", flush=True)
    if bad: sys.exit("digest reads runtime content on the new plans; refusing to train")

    def compile_ms(x):
        import re as _re
        m = _re.search(r'<QueryPlan[^>]*\bCompileTime="(\d+)"', x or "")
        return float(m.group(1)) if m else None

    out = []; t0 = time.time()
    for i, r in enumerate(rows, 1):
        key = (r["dataset"], r["table"], r["column"]); rx = r["inst_regex"]
        f = dict(qid=r["qid"], dataset=r["dataset"], pattern_id=r["pattern_id"],
                 regime=r["regime"], status=r["status"], o=r["_o"], w=r["_w"])
        # regex structure
        a = analyze(rx)
        for k in ("length", "alternation_count", "charclass_count", "max_literal_run",
                  "has_backref", "has_lookahead", "has_neg_class", "has_bounded_repeat",
                  "anchored_start", "anchored_end"):
            f["lib_" + k] = float(a.get(k) or 0)
        f["lib_complexity_ord"] = {"simple": 0, "medium": 1, "complex": 2}.get(
            str(complexity_of(a, r["status"])).lower(), 1)
        f["like_terms"] = _num(r["like_terms"], 0.0)
        # verdict + Stage 2 decision
        f["is_partial"] = 1.0 if r["status"] == "partial" else 0.0
        f["mechanism"] = r["mechanism"] or "none"
        # column profile
        p = prof[f"{r['dataset']}.{r['table']}.{r['column']}"]
        for k in ("reltuples", "avg_len", "max_len", "alphabet", "char_entropy",
                  "n_distinct", "null_frac"):
            f["col_" + k] = _num(p.get(k))
        s = samp[key]
        try:
            cre = re2.compile(rx)
            f["sample_regex_sel"] = sum(1 for x in s if cre.search(x)) / max(len(s), 1)
        except Exception:
            f["sample_regex_sel"] = None
        tf, ntri = trif[key]; pt = set()
        for frag in _literal_frags(rx): pt |= _trigrams(frag)
        fr = [tf.get(t, 1.0 / ntri) for t in pt] or [1.0 / ntri]
        f["min_trigram_freq"], f["mean_trigram_freq"] = min(fr), sum(fr) / len(fr)
        f["n_pattern_trigrams"] = float(len(pt))
        # estimated plans
        pl = plans.get((r["dataset"], r["qid"]), {})
        xo, xw = pl.get("orig_free"), pl.get("rw_free")
        if xo and xw:
            f.update(PD.pair_features(PD.digest(xo), PD.digest(xw)))
        f["gate_overhead_s"] = (compile_ms(xo) or 0.0) / 1000.0   # extra compile of the original
        out.append(f)
        if i % 1000 == 0:
            print(f"  {i:,}/{len(rows):,}  ({time.time() - t0:.0f}s)", flush=True)
    df = pd.DataFrame(out)
    df.to_parquet(OUT)
    print(f"wrote {OUT}: {df.shape}")


ID = {"qid", "dataset", "pattern_id", "regime", "status", "o", "w", "gate_overhead_s"}
# Not a feature since 2026-11-29: the sampled selectivity (sample_regex_sel) cost most of Stage 3's feature time
# and changed none of the gate's results (eval_nosel.py); the column stays in data_full.parquet. Set
# RELIC_KEEP_SAMPLED_SEL=1 to rebuild the earlier feature set (backup: stack_cur/backup_with_sampled_sel).
DROPPED = set() if os.environ.get("RELIC_KEEP_SAMPLED_SEL") == "1" else {"sample_regex_sel"}
GROUPS = {
    "regex":   lambda c: c.startswith("lib_") or c in ("like_terms",),
    "verdict": lambda c: c == "is_partial",
    "plan":    lambda c: c.startswith("pd_"),
    "stage2":  lambda c: c.startswith("mech_"),
    "column":  lambda c: c.startswith("col_") or c in ("min_trigram_freq", "mean_trigram_freq",
                                                       "n_pattern_trigrams"),
    "sampled_sel": lambda c: c == "sample_regex_sel",
}


def matrix(df):
    X = df.drop(columns=[c for c in df.columns if c in ID or c in DROPPED])
    X = pd.get_dummies(X, columns=["mechanism"], prefix="mech", dtype=float)
    for c in X.columns:
        if X[c].dtype == object:
            X[c] = pd.to_numeric(X[c], errors="coerce")
    return X.astype(float)


def evaluate():
    from xgboost import XGBClassifier
    df = pd.read_parquet(OUT)
    X_all = matrix(df)
    o, w = df["o"].values, df["w"].values
    ovh = df["gate_overhead_s"].fillna(0).values
    ds = df["dataset"].values
    orc = np.minimum(o, w).sum(); alw = w.sum()

    def xgb(seed):
        return XGBClassifier(n_estimators=400, max_depth=6, learning_rate=0.05, subsample=0.8,
                             colsample_bytree=0.8, min_child_weight=5, reg_lambda=1.0,
                             eval_metric="logloss", tree_method="hist", n_jobs=4,
                             random_state=seed)

    def lodo(cols, tau, weighted=False):
        X = X_all[cols].values
        y = (o / w >= tau).astype(int)
        sw = np.abs(o - w) if weighted else None
        per_seed, per_db = [], {}
        for seed in SEEDS:
            dec = np.zeros(len(df), bool)
            for d in sorted(set(ds)):
                te = ds == d; tr = ~te
                if len(set(y[tr])) < 2:
                    dec[te] = True; continue
                m = xgb(seed).fit(X[tr], y[tr], sample_weight=(sw[tr] if weighted else None))
                dec[te] = m.predict_proba(X[te])[:, 1] >= THRESHOLD
            cost = np.where(dec, w, o)
            per_seed.append(cost.sum())
            for d in sorted(set(ds)):
                per_db.setdefault(d, []).append(cost[ds == d].sum())
        return np.array(per_seed), {d: float(np.mean(v)) for d, v in per_db.items()}

    def pct(t): return 100 * (t - orc) / orc
    res = dict(n=int(len(df)), oracle=float(orc), always=float(alw), never=float(o.sum()),
               threshold=THRESHOLD, seeds=SEEDS, gate_overhead_total_s=float(ovh.sum()))
    print(f"n = {len(df)}   gate overhead (compiling the original as well) = {ovh.sum():.1f}s total\n")
    print(f"  {'ORACLE':58} {orc:9.1f}s  {pct(orc):+7.2f}%")
    print(f"  {'always rewrite':58} {alw:9.1f}s  {pct(alw):+7.2f}%")
    print(f"  {'never rewrite':58} {o.sum():9.1f}s  {pct(o.sum()):+7.2f}%\n")

    allc = list(X_all.columns)
    def cols_without(*gs):
        return [c for c in allc if not any(GROUPS[g](c) for g in gs)]
    configs = [
        ("XGBoost, all feature groups, tau=1.5  [paper protocol]", allc, 1.5, False),
        ("XGBoost, all feature groups, tau=1.0", allc, 1.0, False),
        ("XGBoost, all groups, tau=1.0, cost-weighted", allc, 1.0, True),
        ("  ablation: without sampled selectivity, tau=1.5", cols_without("sampled_sel"), 1.5, False),
        ("  ablation: without plan features, tau=1.5", cols_without("plan"), 1.5, False),
        ("  ablation: plan features only, tau=1.5", [c for c in allc if GROUPS["plan"](c)], 1.5, False),
    ]
    res["policies"] = {}
    print(f"  LODO, rewrite iff P(beneficial) >= {THRESHOLD}, mean over {len(SEEDS)} seeds"
          f"   (gate cost not yet charged | charged)")
    for name, cols, tau, wt in configs:
        tot, per_db = lodo(cols, tau, wt)
        mu = tot.mean(); muc = mu + ovh.sum()
        rec = 100 * (alw - mu) / (alw - orc)
        print(f"  {name:58} {mu:9.1f}s  {pct(mu):+7.2f}%  | {pct(muc):+7.2f}%"
              f"   recovers {rec:+5.1f}% of the gap  (seed range {pct(tot.min()):+.2f}..{pct(tot.max()):+.2f}%)")
        res["policies"][name.strip()] = dict(tau=tau, weighted=wt, n_features=len(cols),
                                             mean=float(mu), seeds=[float(x) for x in tot],
                                             regret_pct=pct(mu), regret_pct_with_overhead=pct(muc),
                                             gap_recovered_pct=float(rec), per_db=per_db)
    print("\n  per held-out dataset, paper protocol (seconds):")
    pdb = res["policies"]["XGBoost, all feature groups, tau=1.5  [paper protocol]"]["per_db"]
    for d in sorted(pdb):
        m = ds == d
        print(f"     {d:9} always {w[m].sum():9.1f}   gate {pdb[d]:9.1f}   oracle {np.minimum(o[m], w[m]).sum():9.1f}")
    json.dump(res, open(_loc(_OLD_HERE, "gate_full.json"), "w"), indent=1)
    print("\nwrote modeling/gate_full.json")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("cmd", choices=["build", "eval"])
    a = ap.parse_args()
    build() if a.cmd == "build" else evaluate()
