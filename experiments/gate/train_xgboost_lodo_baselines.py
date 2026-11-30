#!/usr/bin/env python3
"""Leave-one-database-out comparison of XGBoost, Qwen3-32B and their stack (stack_cur cards).

Fold d: test = the 1,000 queries of database d; val = the split's 100 validation patterns on the
other nine databases (900); train = the remaining patterns on those nine (8,100) -- the same
cards the GPU box's lodo_cur.sh trains Qwen on.
  xgb    : the paper's configuration and the tuned one (stack_cur/xgb.json), 10 seeds each,
           trained on the fold's train, P(not slower) on its val and test   (--xgb, CPU)
  eval   : per fold, each model's threshold maximises the slower class's MCC on val and the
           stack (logistic regression on logits) is fitted on val; the 10,000 test predictions
           are pooled. Qwen files: stack_cur/lodo/<d>.<val|test>.json (score_mss.py --merge).
  python3 experiments/gate/train_xgboost_lodo_baselines.py --xgb       # -> stack_cur/xgb_lodo.json
  python3 experiments/gate/train_xgboost_lodo_baselines.py             # -> stack_cur/eval_lodo.json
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
import tune_xgboost_heldout_patterns as SX
import stack_common as SE

OUT = _loc(_OLD_HERE, "stack_cur"); LODO = os.path.join(OUT, "lodo")


def folds(df, split):
    val = set(split["val"])
    for d in sorted(df["dataset"].unique()):
        te = (df["dataset"] == d).values
        va = (~te) & df["pattern_id"].isin(val).values
        yield d, (~te) & ~va, va, te


def run_xgb():
    split = json.load(open(os.path.join(OUT, "split.json"))); cfg = json.load(open(os.path.join(OUT, "xgb.json")))
    df = pd.read_parquet(G.OUT); X = G.matrix(df).values
    y = (df["o"] / df["w"] >= G.TAU).astype(int).values; q = df["qid"].values
    out = {}
    for tag in ("paper", "tuned"):
        p = dict(cfg[tag]["config"]); out[tag] = {}
        for d, tr, va, te in folds(df, split):
            pv, pt = np.zeros(va.sum()), np.zeros(te.sum())
            for s in SX.SEEDS:
                m = SX.model(p, s).fit(X[tr], y[tr], sample_weight=SX.weights(y[tr], p["weight"]))
                pv += m.predict_proba(X[va])[:, 1] / len(SX.SEEDS); pt += m.predict_proba(X[te])[:, 1] / len(SX.SEEDS)
            out[tag][d] = dict(val=dict(zip(q[va], map(float, pv))), test=dict(zip(q[te], map(float, pt))))
            print(f"xgb {tag:5} fold {d:9} done", flush=True)
    json.dump(out, open(os.path.join(OUT, "xgb_lodo.json"), "w"))


def evaluate():
    split = json.load(open(os.path.join(OUT, "split.json"))); XL = json.load(open(os.path.join(OUT, "xgb_lodo.json")))
    df = pd.read_parquet(G.OUT).set_index("qid")
    lab = lambda qs: (df.loc[qs, "o"] / df.loc[qs, "w"] >= G.TAU).astype(int).values
    have_q = all(os.path.exists(os.path.join(LODO, f"{d}.test.json")) for d in XL["paper"])
    names = ["XGBoost (paper)", "XGBoost (tuned)"] + (["Qwen3-32B", "Stack (XGBoost + Qwen3-32B)"] if have_q else [])
    pooled = {n: dict(q=[], p=[], rw=[]) for n in names}
    for d in sorted(XL["paper"]):
        va, te = sorted(XL["paper"][d]["val"]), sorted(XL["paper"][d]["test"])
        yv = lab(va); P = {}
        for tag, n in (("paper", "XGBoost (paper)"), ("tuned", "XGBoost (tuned)")):
            P[n] = (np.array([XL[tag][d]["val"][x] for x in va]), np.array([XL[tag][d]["test"][x] for x in te]))
        if have_q:
            QV, QT = SE.qwen_probs(os.path.join(LODO, f"{d}.val.json")), SE.qwen_probs(os.path.join(LODO, f"{d}.test.json"))
            P["Qwen3-32B"] = (np.array([QV[x] for x in va]), np.array([QT[x] for x in te]))
            xv, xt = P["XGBoost (tuned)"]; qv, qt = P["Qwen3-32B"]
            lr = LogisticRegression(class_weight="balanced").fit(np.c_[SE.logit(xv), SE.logit(qv)], yv)
            P["Stack (XGBoost + Qwen3-32B)"] = (lr.predict_proba(np.c_[SE.logit(xv), SE.logit(qv)])[:, 1],
                                                lr.predict_proba(np.c_[SE.logit(xt), SE.logit(qt)])[:, 1])
        for n in names:
            pv, pt = P[n]; thr = SE.best_threshold(pv, yv)
            pooled[n]["q"] += te; pooled[n]["p"] += list(pt); pooled[n]["rw"] += list(pt >= thr)
    res = {}
    for n in names:
        qs = pooled[n]["q"]; p = np.array(pooled[n]["p"]); rw = np.array(pooled[n]["rw"])
        y = lab(qs); o, w, ds = df.loc[qs, "o"].values, df.loc[qs, "w"].values, df.loc[qs, "dataset"].values
        slower = y == 0; chosen = np.where(rw, w, o); sp = np.where(rw, o / w, 1.0)
        res[n] = dict(roc_auc=float(roc_auc_score(slower, 1 - p)), pr_auc=float(average_precision_score(slower, 1 - p)),
                      mcc=float(matthews_corrcoef(slower, ~rw)), slower_left=int((slower & rw).sum()),
                      productive_declined=int((~slower & ~rw).sum()), regret_s=float((chosen - np.minimum(o, w)).sum()),
                      box_q1={d: round(SE.q1(sp[ds == d]), 3) for d in sorted(set(ds))},
                      slower_left_by_db={d: int((slower & rw)[ds == d].sum()) for d in sorted(set(ds))})
    res["_meta"] = dict(n=len(pooled[names[0]]["q"]), always_regret_s=float((df["w"] - np.minimum(df["o"], df["w"])).sum()))
    json.dump(res, open(os.path.join(OUT, "eval_lodo.json"), "w"), indent=1)
    print(f"LODO, 10 folds pooled ({res['_meta']['n']} queries); always-rewrite regret {res['_meta']['always_regret_s']:.0f} s")
    print(f"{'model':30} {'ROC-AUC':>7} {'PR-AUC':>7} {'MCC':>6} {'left':>5} {'prod.decl':>9} {'regret s':>9}")
    for n in names:
        r = res[n]
        print(f"{n:30} {r['roc_auc']:7.3f} {r['pr_auc']:7.3f} {r['mcc']:6.3f} {r['slower_left']:5d} {r['productive_declined']:9d} {r['regret_s']:9.1f}")
    print("box Q1 per dataset:"); [print(f"  {n:30} {res[n]['box_q1']}") for n in names]


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--xgb", action="store_true"); a = ap.parse_args()
    run_xgb() if a.xgb else evaluate()
