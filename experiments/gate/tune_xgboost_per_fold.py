#!/usr/bin/env python3
"""XGBoost tuned inside each leave-one-database-out fold, so the held-out database plays no part in
choosing the settings.

Fold d: train = the fold's 8,100 training queries (the nine other databases, minus the validation
patterns), val = its 900 validation queries (the split's 100 validation patterns on those nine). The
candidates are those of stack_cur_xgb.py -- the paper's configuration and 80 random ones (seed 0) over the
booster's settings and the class weighting. Each is trained once on train (seed 0) and scored by the
PR-AUC of the slower class on val; the best is refitted with 10 seeds, and its mean P(not slower) on val
and test is written to stack_cur/xgb_lodo.json under "tuned_fold" (the other entries are kept), the
chosen settings and the search to stack_cur/xgb_fold_search.json.
  python3 experiments/gate/tune_xgboost_per_fold.py"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
import os, sys, json, time, random
HERE = os.path.dirname(os.path.abspath(__file__)); pass
import numpy as np, pandas as pd
from sklearn.metrics import average_precision_score
import gate_features as G, tune_xgboost_heldout_patterns as SX

OUT = _loc(_OLD_HERE, "stack_cur")
split = json.load(open(os.path.join(OUT, "split.json"))); val = set(split["val"])
df = pd.read_parquet(G.OUT); Xv = G.matrix(df).values; y = (df["o"] / df["w"] >= G.TAU).astype(int).values; qid = df["qid"].values
base = dict(n_estimators=400, max_depth=6, learning_rate=0.05, subsample=0.8, colsample_bytree=0.8,
            min_child_weight=5, reg_lambda=1.0, gamma=0.0, weight="balanced")
rng = random.Random(0); trials = [dict(base, name="paper")]
for t in range(SX.N_TRIALS):                       # the same draw, in the same order, as stack_cur_xgb.py
    trials.append(dict(name=f"t{t}", n_estimators=rng.choice([200, 400, 600, 800, 1200]),
                       max_depth=rng.choice([3, 4, 5, 6, 8, 10]), learning_rate=rng.choice([0.01, 0.02, 0.05, 0.1, 0.2]),
                       subsample=rng.choice([0.6, 0.7, 0.8, 0.9, 1.0]), colsample_bytree=rng.choice([0.5, 0.6, 0.8, 1.0]),
                       min_child_weight=rng.choice([1, 2, 5, 10]), reg_lambda=rng.choice([0.1, 1.0, 3.0, 10.0]),
                       gamma=rng.choice([0.0, 0.5, 1.0, 3.0]), weight=rng.choice(["balanced", "sqrt", "none"])))
search, probs, t0 = {}, {}, time.time()
for d in sorted(df["dataset"].unique()):
    te = (df["dataset"] == d).values; va = (~te) & df["pattern_id"].isin(val).values; tr = (~te) & ~va
    res = []
    for p in trials:
        m = SX.model(p, 0).fit(Xv[tr], y[tr], sample_weight=SX.weights(y[tr], p["weight"]))
        res.append(dict(p, val_pr_auc=float(average_precision_score(1 - y[va], 1 - m.predict_proba(Xv[va])[:, 1]))))
    res.sort(key=lambda r: -r["val_pr_auc"]); best = res[0]
    pv, pt = np.zeros(va.sum()), np.zeros(te.sum())
    for s in SX.SEEDS:
        m = SX.model(best, s).fit(Xv[tr], y[tr], sample_weight=SX.weights(y[tr], best["weight"]))
        pv += m.predict_proba(Xv[va])[:, 1] / len(SX.SEEDS); pt += m.predict_proba(Xv[te])[:, 1] / len(SX.SEEDS)
    probs[d] = dict(val=dict(zip(qid[va], map(float, pv))), test=dict(zip(qid[te], map(float, pt))))
    search[d] = dict(chosen={k: best[k] for k in list(base) + ["name"]}, chosen_val_pr_auc=best["val_pr_auc"],
                     paper_rank=1 + [r["name"] for r in res].index("paper"), search=res)
    print(f"fold {d:9} best {best['name']:6} val PR-AUC {best['val_pr_auc']:.3f}  "
          f"{ {k: best[k] for k in ('n_estimators', 'max_depth', 'learning_rate', 'min_child_weight', 'weight')} }  "
          f"(paper rank {search[d]['paper_rank']})  {time.time() - t0:.0f}s", flush=True)
XL = json.load(open(os.path.join(OUT, "xgb_lodo.json"))); XL["tuned_fold"] = probs
json.dump(XL, open(os.path.join(OUT, "xgb_lodo.json"), "w"))
json.dump(dict(candidates=len(trials), folds=search), open(os.path.join(OUT, "xgb_fold_search.json"), "w"), indent=1)
print(f"PER-FOLD TUNING DONE in {time.time() - t0:.0f}s", flush=True)
