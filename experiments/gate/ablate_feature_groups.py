#!/usr/bin/env python3
"""Feature-group ablation of the gate's tree, leave-one-database-out, as the paper groups the
features (Table "Feature groups"):

  regex       Regex structure      lib_*
  outcome     Rewrite outcome      is_partial, like_terms
  plan        Optimizer inputs     pd_* (both estimated plans and their comparisons)
  sequencing  Sequencing strategy  mech_* (Stage 2's form: unforced, CASE, OFFSET 0)
  table       Table and column     col_reltuples, col_null_frac, col_avg_len, col_max_len
  sample      Column sample        col_n_distinct, col_alphabet, col_char_entropy,
                                   min_trigram_freq, mean_trigram_freq, n_pattern_trigrams
(six groups since 2026-11-29, as the paper's feature table now groups them; the five-group run is kept
in feature_group_ablation.five_groups.py / stack_cur/feature_group_ablation.five_groups.json)

Fold d: train on the fold's 8,100 training queries with the settings tuned inside the fold
(stack_cur/xgb_fold_search.json), test on the held-out database's 1,000; P(not slower) is the
mean over a set of three seeds, and each variant is scored for three seed sets (0-2, 3-5, 6-8): the
mean and the range are reported, the range being the seed noise. Variants: all features; each group removed; each group alone; and all features
with col_n_distinct (a page sample's distinct count scaled to the table) replaced by the distinct
count of SQL Server's statistics on the column (1 / All density, all 17 built from a full
scan; optimizer_probes/45_column_cardinality.py). Scored pooled over the 10,000
queries: PR-AUC and ROC-AUC of the slower class.

  python3 experiments/gate/ablate_feature_groups.py   -> data/gate/stack/feature_group_ablation.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, json, time
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE); pass
import numpy as np, pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score
import gate_features as G, tune_xgboost_heldout_patterns as SX

OUT = _loc(_OLD_HERE, "stack_cur"); SEED_SETS = ((0, 1, 2), (3, 4, 5), (6, 7, 8))
FOLD = {d: v["chosen"] for d, v in json.load(open(os.path.join(OUT, "xgb_fold_search.json")))["folds"].items()}
split = json.load(open(os.path.join(OUT, "split.json"))); val = set(split["val"])
df = pd.read_parquet(G.OUT); X = G.matrix(df); cols = list(X.columns)
y = (df["o"] / df["w"] >= G.TAU).astype(int).values; slower = 1 - y
TABLE = {"col_reltuples", "col_null_frac", "col_avg_len", "col_max_len"}
GRP = {"regex": lambda c: c.startswith("lib_"),
       "outcome": lambda c: c in ("is_partial", "like_terms"),
       "plan": lambda c: c.startswith("pd_"),
       "sequencing": lambda c: c.startswith("mech_"),
       "table": lambda c: c in TABLE,
       "sample": lambda c: (c.startswith("col_") and c not in TABLE) or c in ("sample_regex_sel", "min_trigram_freq", "mean_trigram_freq", "n_pattern_trigrams")}
assert all(sum(f(c) for f in GRP.values()) == 1 for c in cols), [c for c in cols if sum(f(c) for f in GRP.values()) != 1]

# the engine's distinct count per column (on the server the profiles were built on)
CC = {f"{r['dataset']}.{r['table']}.{r['column']}": r["distinct_stats"] for f in ("column_cardinality.json",)
      for r in json.load(open(_loc(_OLD_PROJ, "sqlserver", "optimizer_probes", f)))}
camp = pd.concat([pd.read_csv(_loc(_OLD_PROJ, "sqlserver", "campaign_final", f"{d}.csv"), usecols=["qid", "dataset", "table", "column"])
                  for d in sorted(df["dataset"].unique())]).set_index("qid")
key = camp.loc[df["qid"], ["dataset", "table", "column"]].astype(str).agg(".".join, axis=1).values
assert len(CC) == 17 and set(key) <= set(CC)
X_engine = X.copy(); X_engine["col_n_distinct"] = [float(CC[k]) for k in key]

variants = [("all", cols, X)] + [(f"without {g}", [c for c in cols if not GRP[g](c)], X) for g in GRP] \
         + [(f"only {g}", [c for c in cols if GRP[g](c)], X) for g in GRP] + [("all, engine distinct count", cols, X_engine)]
res, t0 = {}, time.time()
for name, use, M in variants:
    Mv = M[use].values.astype(np.float32); pr, roc = [], []
    for seeds in SEED_SETS:                      # one score per seed set; the spread is the seed noise
        p = np.zeros(len(df))
        for d, cfg in FOLD.items():
            te = (df["dataset"] == d).values; tr = (~te) & ~df["pattern_id"].isin(val).values
            for s in seeds:
                m = SX.model(cfg, s).fit(Mv[tr], y[tr], sample_weight=SX.weights(y[tr], cfg["weight"]))
                p[te] += m.predict_proba(Mv[te])[:, 1] / len(seeds)
        pr.append(float(average_precision_score(slower, 1 - p))); roc.append(float(roc_auc_score(slower, 1 - p)))
    res[name] = dict(n_features=len(use), pr_auc=float(np.mean(pr)), roc_auc=float(np.mean(roc)), pr_auc_sets=pr, roc_auc_sets=roc)
    print(f"{name:30} {len(use):3} features  PR-AUC {np.mean(pr):.3f} ({min(pr):.3f}-{max(pr):.3f})  "
          f"ROC-AUC {np.mean(roc):.3f} ({min(roc):.3f}-{max(roc):.3f})  ({time.time() - t0:.0f}s)", flush=True)
json.dump(dict(seed_sets=[list(x) for x in SEED_SETS], groups={g: [c for c in cols if GRP[g](c)] for g in GRP}, slower_share=float(slower.mean()),
               engine_distinct=CC, results=res), open(os.path.join(OUT, "feature_group_ablation.json"), "w"), indent=1)
print("ABLATION DONE", flush=True)
