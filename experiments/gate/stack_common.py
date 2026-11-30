#!/usr/bin/env python3
"""XGBoost vs Qwen3-32B vs their stack on the held-out-pattern TEST set (stack_cur_prep.py).

Every model outputs P(not slower). On VAL (1,000 queries, patterns disjoint from train and test):
  * each model's decision threshold is chosen to maximise the MCC of the slower class
    (the same rule for every model), the gate rewriting iff P >= threshold;
  * the stack is a logistic regression over the models' logits, fitted on VAL.
Reported on TEST (2,000): ROC-AUC and PR-AUC of the slower class, MCC, slower precision and
recall, slower rewrites let through, productive rewrites declined, regret against the per-query
oracle (seconds), inference cost, and the per-dataset lower box edge (25th percentile of the
gated speedup, a declined query counting 1x) -- with paired bootstrap 95% intervals for the
differences in PR-AUC and MCC against XGBoost.

  python3 experiments/gate/stack_common.py [--qwen-val V.json --qwen-test T.json]
Qwen files: score_mss.py output (rows of qid, prob = P(beneficial) = P(not slower)).
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
import os, sys, json, argparse
HERE = os.path.dirname(os.path.abspath(__file__))
pass
import numpy as np, pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score, matthews_corrcoef
import gate_features as G

OUT = _loc(_OLD_HERE, "stack_cur")
# Qwen3-32B's scores the paper's gate reads (2026-11-29): the existing adapters on cards without the sampled
# selectivity (cards_nosel.py, score_nosel.py). The scores on the original cards stay in stack_cur/lodo/ and
# stack_cur/qwen_*_ck934.json.
def qwen_lodo(d, split):
    return os.path.join(OUT, "lodo_nosel", f"{d}.{split}.json")


def qwen_heldout(split):
    return os.path.join(OUT, "lodo_nosel", f"heldout.{split}.json")
logit = lambda p: np.log(np.clip(p, 1e-6, 1 - 1e-6) / (1 - np.clip(p, 1e-6, 1 - 1e-6)))


def qwen_probs(path):
    d = json.load(open(path)); rows = d["rows"] if isinstance(d, dict) else d
    return {r["qid"]: float(r["prob"]) for r in rows}


def best_threshold(p, y):
    cand = np.unique(np.round(p, 4))
    return float(max(cand, key=lambda t: matthews_corrcoef(1 - y, (p < t).astype(int))))


def q1(v):
    v = np.sort(np.asarray(v)); n = len(v); i = 0.25 * (n - 1); lo = int(i)
    return float(v[lo] + (v[min(lo + 1, n - 1)] - v[lo]) * (i - lo))


def score(p, thr, y, o, w, ds):
    rewrite = p >= thr; slower = y == 0
    chosen = np.where(rewrite, w, o); oracle = np.minimum(o, w)
    sp = np.where(rewrite, o / w, 1.0)
    return dict(roc_auc=float(roc_auc_score(slower, 1 - p)), pr_auc=float(average_precision_score(slower, 1 - p)),
                mcc=float(matthews_corrcoef(slower, ~rewrite)), threshold=thr,
                slower_precision=float((slower & ~rewrite).sum() / max((~rewrite).sum(), 1)),
                slower_recall=float((slower & ~rewrite).sum() / max(slower.sum(), 1)),
                slower_left=int((slower & rewrite).sum()), productive_declined=int((~slower & ~rewrite).sum()),
                declined=int((~rewrite).sum()), regret_s=float((chosen - oracle).sum()),
                always_regret_s=float((w - oracle).sum()),
                box_q1={d: round(q1(sp[ds == d]), 3) for d in sorted(set(ds))})


def boot(pa, pb, y, thra, thrb, n=2000, seed=0):
    rng = np.random.default_rng(seed); dpr, dmcc = [], []
    for _ in range(n):
        i = rng.integers(0, len(y), len(y)); s = y[i] == 0
        dpr.append(average_precision_score(s, 1 - pb[i]) - average_precision_score(s, 1 - pa[i]))
        dmcc.append(matthews_corrcoef(s, pb[i] < thrb) - matthews_corrcoef(s, pa[i] < thra))
    ci = lambda v: [float(np.percentile(v, 2.5)), float(np.percentile(v, 97.5))]
    return dict(d_pr_auc_ci=ci(dpr), d_mcc_ci=ci(dmcc))


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--qwen-val"); ap.add_argument("--qwen-test")
    ap.add_argument("--qwen-seconds", type=float, default=None, help="Qwen inference seconds per query")
    a = ap.parse_args()
    split = json.load(open(os.path.join(OUT, "split.json")))
    df = pd.read_parquet(G.OUT).set_index("qid")
    X = json.load(open(os.path.join(OUT, "xgb.json")))
    va = sorted(X["tuned"]["val"]); te = sorted(X["tuned"]["test"])
    yv = (df.loc[va, "o"] / df.loc[va, "w"] >= G.TAU).astype(int).values
    yt = (df.loc[te, "o"] / df.loc[te, "w"] >= G.TAU).astype(int).values
    ot, wt, dst = df.loc[te, "o"].values, df.loc[te, "w"].values, df.loc[te, "dataset"].values
    models = {f"XGBoost ({k})": (np.array([X[k]["val"][q] for q in va]), np.array([X[k]["test"][q] for q in te]))
              for k in ("paper", "tuned")}
    if a.qwen_val and a.qwen_test:
        QV, QT = qwen_probs(a.qwen_val), qwen_probs(a.qwen_test)
        models["Qwen3-32B"] = (np.array([QV[q] for q in va]), np.array([QT[q] for q in te]))
        xv, xt = models["XGBoost (tuned)"]; qv, qt = models["Qwen3-32B"]
        lr = LogisticRegression(C=1.0, class_weight="balanced").fit(np.c_[logit(xv), logit(qv)], yv)
        models["Stack (XGBoost + Qwen3-32B)"] = (lr.predict_proba(np.c_[logit(xv), logit(qv)])[:, 1],
                                                 lr.predict_proba(np.c_[logit(xt), logit(qt)])[:, 1])
    res = {}
    for name, (pv, pt) in models.items():
        thr = best_threshold(pv, yv)
        res[name] = score(pt, thr, yt, ot, wt, dst)
    ref = models["XGBoost (tuned)"]; rthr = res["XGBoost (tuned)"]["threshold"]
    for name in res:
        if name != "XGBoost (tuned)":
            res[name]["vs_tuned_xgb"] = boot(ref[1], models[name][1], yt, rthr, res[name]["threshold"])
    res["_meta"] = dict(n_val=len(va), n_test=len(te), slower_test=int((yt == 0).sum()),
                        qwen_seconds_per_query=a.qwen_seconds)
    json.dump(res, open(os.path.join(OUT, "eval.json"), "w"), indent=1)
    print(f"TEST: {len(te)} queries, {int((yt == 0).sum())} slower; thresholds chosen on VAL ({len(va)})")
    print(f"{'model':30} {'ROC-AUC':>7} {'PR-AUC':>7} {'MCC':>6} {'recall':>6} {'prec':>6} {'left':>5} {'prod.decl':>9} {'regret s':>9}")
    for name, r in res.items():
        if name.startswith("_"): continue
        print(f"{name:30} {r['roc_auc']:7.3f} {r['pr_auc']:7.3f} {r['mcc']:6.3f} {r['slower_recall']:6.3f} {r['slower_precision']:6.3f} "
              f"{r['slower_left']:5d} {r['productive_declined']:9d} {r['regret_s']:9.1f}"
              + (f"   dPR-AUC CI {np.round(r['vs_tuned_xgb']['d_pr_auc_ci'], 3).tolist()} dMCC CI {np.round(r['vs_tuned_xgb']['d_mcc_ci'], 3).tolist()}"
                 if "vs_tuned_xgb" in r else ""))
    print("always-rewrite regret on TEST:", round(next(iter(res.values()))["always_regret_s"], 1), "s")
    print("box Q1 (gated) per dataset:", {n: r["box_q1"] for n, r in res.items() if not n.startswith("_")})


if __name__ == "__main__":
    main()
