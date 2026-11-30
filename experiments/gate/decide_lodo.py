#!/usr/bin/env python3
"""Per-query decisions of the paper's Stage 4 gate, leave-one-database-out, all 10,000 queries.

Gate (Section 5): the strict cost rule -- a rewrite reaches the classifier only if the estimated cost
ratio original/rewrite exceeds 1 (pd_log_cost_ratio > 0) -- then the stack: XGBoost tuned inside each
fold on its nine training databases (stack_cur_xgb_fold.py; stack_cur/xgb_lodo.json "tuned_fold", mean
probability of 10 seeds) and Qwen3-32B
(stack_cur/lodo/<d>.<val|test>.json), combined by a balanced logistic regression on their logits;
the combiner and the threshold (the one maximising the slower class's MCC) are fitted on the fold's
validation patterns. One decision per query (the tree is already seed-averaged; Qwen is trained
once per fold), written in the format experiments/gate/figure_gate_boxplot.py reads (seeds = [0]).

  python3 experiments/gate/decide_lodo.py   -> data/gate/decisions_lodo.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
import os, sys, json
HERE = os.path.dirname(os.path.abspath(__file__)); pass
import numpy as np, pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, matthews_corrcoef, roc_auc_score
import gate_features as G, stack_common as SE

OUT = _loc(_OLD_HERE, "stack_cur")
df = pd.read_parquet(G.OUT).set_index("qid")
XL = json.load(open(os.path.join(OUT, "xgb_lodo.json")))["tuned_fold"]
lab = lambda qs: (df.loc[qs, "o"] / df.loc[qs, "w"] >= G.TAU).astype(int).values
queries, P = [], {}
for d in sorted(XL):
    va, te = sorted(XL[d]["val"]), sorted(XL[d]["test"]); yv = lab(va)
    QV, QT = SE.qwen_probs(SE.qwen_lodo(d, "val")), SE.qwen_probs(SE.qwen_lodo(d, "test"))
    xv, xt = np.array([XL[d]["val"][q] for q in va]), np.array([XL[d]["test"][q] for q in te])
    qv, qt = np.array([QV[q] for q in va]), np.array([QT[q] for q in te])
    lr = LogisticRegression(class_weight="balanced").fit(np.c_[SE.logit(xv), SE.logit(qv)], yv)
    pv = lr.predict_proba(np.c_[SE.logit(xv), SE.logit(qv)])[:, 1]; pt = lr.predict_proba(np.c_[SE.logit(xt), SE.logit(qt)])[:, 1]
    thr = SE.best_threshold(pv, yv)
    for q, p in zip(te, pt):
        r = df.loc[q]; passes = float(r["pd_log_cost_ratio"]) > 0
        queries.append(dict(qid=q, dataset=d, o=float(r["o"]), w=float(r["w"]), p_stack=float(p), threshold=float(thr),
                            cost_rule_passes=passes, rewrite=[bool(passes and p >= thr)]))
o = np.array([q["o"] for q in queries]); w = np.array([q["w"] for q in queries]); k = np.array([q["rewrite"][0] for q in queries])
p = np.array([q["p_stack"] for q in queries]); passes = np.array([q["cost_rule_passes"] for q in queries])
sp = o / w; sl = sp < 1; real = (sp < 0.9) & (w - o > 0.1)
tp = int((sl & ~k).sum()); fp = int((~sl & ~k).sum()); fn = int((sl & k).sum())
tot = dict(n=len(queries), slower=int(sl.sum()), slower_left=fn, real_left=int((real & k).sum()), real=int(real.sum()),
           caught=tp, productive_declined=fp, declined=int((~k).sum()), declined_by_cost_rule=int((~passes).sum()),
           precision=tp / max(tp + fp, 1), recall=tp / max(tp + fn, 1), mcc=float(matthews_corrcoef(sl, ~k)),
           stack_pr_auc=float(average_precision_score(sl, 1 - p)), stack_roc_auc=float(roc_auc_score(sl, 1 - p)),
           total_time_s=float(np.where(k, w, o).sum()), always_time_s=float(w.sum()), original_time_s=float(o.sum()),
           regret_s=float((np.where(k, w, o) - np.minimum(o, w)).sum()), always_regret_s=float((w - np.minimum(o, w)).sum()),
           gmean=float(np.exp(np.log(np.where(k, sp, 1.0)).mean())), always_gmean=float(np.exp(np.log(sp).mean())))
tot["f1"] = 2 * tot["precision"] * tot["recall"] / max(tot["precision"] + tot["recall"], 1e-12)
json.dump(dict(policy="strict cost rule, then stack (per-fold tuned XGBoost + Qwen3-32B)", threshold="per fold, max MCC on validation",
               seeds=[0], totals=tot, queries=queries), open(_loc(_OLD_HERE, "gate_decisions_lodo_stack.json"), "w"))
print(json.dumps(tot, indent=1))
