#!/usr/bin/env python3
"""XGBoost for the XGBoost / Qwen3-32B / stack comparison (experiments/gate/build_llm_cards.py split).

Random search (N_TRIALS configurations, seed 0) over the booster's settings and the class
weighting; every configuration is trained on TRAIN (7,000) and scored on VAL (1,000) by the
PR-AUC of the slower class (threshold-free, focused on the rare class). The paper's own
configuration (summarize_gate_baselines.xgb) is kept as a baseline. The selected and the baseline model are then
refitted on TRAIN with 10 seeds and their mean P(not slower) written for VAL and TEST, so the
stack and the evaluation (stack_cur_eval.py) see exactly what a deployment would.

  python3 experiments/gate/tune_xgboost_heldout_patterns.py      # -> data/gate/stack/xgb.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
import os, sys, json, random, time
HERE = os.path.dirname(os.path.abspath(__file__))
pass
import numpy as np, pandas as pd
from xgboost import XGBClassifier
from sklearn.metrics import average_precision_score, roc_auc_score
import gate_features as G

OUT = _loc(_OLD_HERE, "stack_cur"); N_TRIALS = 80; SEEDS = list(range(10))


def weights(y, mode):
    n1, n0 = int((y == 1).sum()), int((y == 0).sum())
    w0 = {"balanced": n1 / max(n0, 1), "sqrt": (n1 / max(n0, 1)) ** 0.5, "none": 1.0}[mode]
    return np.where(y == 0, w0, 1.0)


def model(p, seed):
    return XGBClassifier(n_estimators=p["n_estimators"], max_depth=p["max_depth"], learning_rate=p["learning_rate"],
                         subsample=p["subsample"], colsample_bytree=p["colsample_bytree"],
                         min_child_weight=p["min_child_weight"], reg_lambda=p["reg_lambda"], gamma=p["gamma"],
                         eval_metric="logloss", tree_method="hist", n_jobs=8, random_state=seed)


def main():
    split = json.load(open(os.path.join(OUT, "split.json")))
    df = pd.read_parquet(G.OUT)
    X = G.matrix(df); cols = list(X.columns); Xv = X.values
    y = (df["o"] / df["w"] >= G.TAU).astype(int).values           # 1 = not slower
    part = df["pattern_id"].map({p: s for s in ("train", "val", "test") for p in split[s]}).values
    tr, va, te = part == "train", part == "val", part == "test"
    print(f"train {tr.sum()} val {va.sum()} test {te.sum()}  slower share val {1 - y[va].mean():.3f}", flush=True)
    base = dict(n_estimators=400, max_depth=6, learning_rate=0.05, subsample=0.8, colsample_bytree=0.8,
                min_child_weight=5, reg_lambda=1.0, gamma=0.0, weight="balanced")     # summarize_gate_baselines.xgb
    rng = random.Random(0); trials = [dict(base, name="paper")]
    for t in range(N_TRIALS):
        trials.append(dict(name=f"t{t}", n_estimators=rng.choice([200, 400, 600, 800, 1200]),
                           max_depth=rng.choice([3, 4, 5, 6, 8, 10]), learning_rate=rng.choice([0.01, 0.02, 0.05, 0.1, 0.2]),
                           subsample=rng.choice([0.6, 0.7, 0.8, 0.9, 1.0]), colsample_bytree=rng.choice([0.5, 0.6, 0.8, 1.0]),
                           min_child_weight=rng.choice([1, 2, 5, 10]), reg_lambda=rng.choice([0.1, 1.0, 3.0, 10.0]),
                           gamma=rng.choice([0.0, 0.5, 1.0, 3.0]), weight=rng.choice(["balanced", "sqrt", "none"])))
    t0 = time.time(); res = []
    for p in trials:
        m = model(p, 0).fit(Xv[tr], y[tr], sample_weight=weights(y[tr], p["weight"]))
        ps = 1 - m.predict_proba(Xv[va])[:, 1]                     # P(slower)
        res.append(dict(p, val_pr_auc=float(average_precision_score(1 - y[va], ps)),
                        val_roc_auc=float(roc_auc_score(1 - y[va], ps))))
    res.sort(key=lambda r: -r["val_pr_auc"])
    print(f"{len(trials)} configurations in {time.time() - t0:.0f}s; best by val PR-AUC:", flush=True)
    for r in res[:5]:
        print(f"   {r['name']:6} PR-AUC {r['val_pr_auc']:.3f} ROC-AUC {r['val_roc_auc']:.3f}  "
              f"{ {k: r[k] for k in ('n_estimators', 'max_depth', 'learning_rate', 'min_child_weight', 'weight')} }")
    paper = next(r for r in res if r["name"] == "paper")
    print(f"   paper  PR-AUC {paper['val_pr_auc']:.3f} ROC-AUC {paper['val_roc_auc']:.3f} (rank {res.index(paper) + 1})")
    out = dict(search=res, n_trials=N_TRIALS, cols=cols)
    for tag, p in (("tuned", res[0]), ("paper", paper)):
        pv, pt = np.zeros(va.sum()), np.zeros(te.sum())
        for s in SEEDS:
            m = model(p, s).fit(Xv[tr], y[tr], sample_weight=weights(y[tr], p["weight"]))
            pv += m.predict_proba(Xv[va])[:, 1] / len(SEEDS); pt += m.predict_proba(Xv[te])[:, 1] / len(SEEDS)
        out[tag] = dict(config={k: p[k] for k in base}, val=dict(zip(df.loc[va, "qid"], map(float, pv))),
                        test=dict(zip(df.loc[te, "qid"], map(float, pt))))
    json.dump(out, open(os.path.join(OUT, "xgb.json"), "w"))
    print("wrote modeling/stack_cur/xgb.json (10-seed mean P(not slower) on val and test, tuned and paper configs)")


if __name__ == "__main__":
    main()
