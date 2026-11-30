#!/usr/bin/env python3
"""Train the gate RELIC's pipeline loads (src/relic/models/gate/), from the evaluated configuration.

The paper evaluates the gate held out by database and by pattern. A deployment needs one trained gate; this is the
held-out-pattern one: XGBoost with the settings tuned on that split's validation patterns (data/gate/stack/xgb.json
"tuned"), trained on its 700 training patterns with the paper's ten seeds, and the combiner and decline threshold
fitted on its 100 validation patterns with the language model's scores there (data/gate/stack/lodo_nosel/
heldout.val.json). Before anything is written, the ten trees' mean probabilities on the validation and test queries
are checked against the evaluated ones (xgb.json), and the threshold against the paper's (data/gate/gate_summary.json).

Written: tree_seed<k>.ubj (the ten models), gate_spec.json (feature order, combiner, thresholds -- the stack's, and the
tree's alone for running without the language model -- and what each was fitted on).
  python3 experiments/gate/train_deployable_gate.py
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import os, json
import numpy as np, pandas as pd
from sklearn.linear_model import LogisticRegression
import gate_features as G, tune_xgboost_heldout_patterns as SX, stack_common as SE

OUT = os.path.join(_layout.ROOT, "src", "relic", "models", "gate")
split = json.load(open(_loc("modeling", "stack_cur", "split.json")))
XJ = json.load(open(_loc("modeling", "stack_cur", "xgb.json")))["tuned"]
cfg = XJ["config"]
df = pd.read_parquet(G.OUT)
X = G.matrix(df); cols = list(X.columns); Xv = X.values.astype(np.float32)
y = (df["o"] / df["w"] >= G.TAU).astype(int).values; qid = df["qid"].values
part = df["pattern_id"].map({p: s for s in ("train", "val", "test") for p in split[s]}).values
tr, va, te = part == "train", part == "val", part == "test"
models, pv, pt = [], np.zeros(va.sum()), np.zeros(te.sum())
for s in SX.SEEDS:
    m = SX.model(cfg, s).fit(Xv[tr], y[tr], sample_weight=SX.weights(y[tr], cfg["weight"]))
    models.append(m); pv += m.predict_proba(Xv[va])[:, 1] / len(SX.SEEDS); pt += m.predict_proba(Xv[te])[:, 1] / len(SX.SEEDS)
ev = np.array([XJ["val"][q] for q in qid[va]]); et = np.array([XJ["test"][q] for q in qid[te]])
assert np.allclose(pv, ev, atol=1e-6) and np.allclose(pt, et, atol=1e-6), "the retrained trees differ from the evaluated ones"
QV = SE.qwen_probs(SE.qwen_heldout("val")); qv = np.array([QV[q] for q in qid[va]])
lr = LogisticRegression(class_weight="balanced").fit(np.c_[SE.logit(pv), SE.logit(qv)], y[va])
sv = lr.predict_proba(np.c_[SE.logit(pv), SE.logit(qv)])[:, 1]
thr_stack, thr_tree = SE.best_threshold(sv, y[va]), SE.best_threshold(pv, y[va])
paper_thr = json.load(open(_loc("modeling", "gate_summary.json")))["pattern"]["threshold"]
assert abs(thr_stack - paper_thr) < 1e-12, (thr_stack, paper_thr)
os.makedirs(OUT, exist_ok=True)
files = []
for s, m in zip(SX.SEEDS, models):
    f = f"tree_seed{s}.ubj"; m.save_model(os.path.join(OUT, f)); files.append(f)
spec = dict(
    label="not slower: original elapsed time / rewrite elapsed time >= 1",
    cost_rule="decline unless the estimated cost ratio original/rewrite exceeds 1 (pd_log_cost_ratio > 0); a tie is declined",
    features=cols,
    tree=dict(files=files, config={k: cfg[k] for k in cfg if k not in ("name", "val_pr_auc", "val_roc_auc")},
              score="mean P(not slower) of the models"),
    combiner=dict(kind="logistic regression on [logit(P_tree), logit(P_llm)], balanced class weights",
                  coef=[float(c) for c in lr.coef_[0]], intercept=float(lr.intercept_[0])),
    threshold_stack=float(thr_stack), threshold_tree=float(thr_tree),
    decline="decline when the score (the stack's, or the tree's alone without the language model) is below its threshold",
    llm=dict(base_model="Qwen/Qwen3-32B", base_revision="9216db5781bf21249d130ec9da846c4624c16137",
             adapter="qwen3-32b-adapter/ (QLoRA, rank 16; trained by experiments/gate/gpu/finetune_heldout_patterns.sh, "
                     "checkpoint 934)", card="relic.gate_card.render", scorer="relic.llm_scorer.QwenCardScorer"),
    fitted_on=dict(trees=f"{int(tr.sum())} queries of the {len(split['train'])} training patterns",
                   combiner_and_thresholds=f"{int(va.sum())} queries of the {len(split['val'])} validation patterns"))
json.dump(spec, open(os.path.join(OUT, "gate_spec.json"), "w"), indent=1)
size = sum(os.path.getsize(os.path.join(OUT, f)) for f in files)
print(f"{len(files)} trees ({size / 1e6:.1f} MB) and gate_spec.json in {OUT}; thresholds: stack {thr_stack:.4f}, tree alone {thr_tree:.4f}")
