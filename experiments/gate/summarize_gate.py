#!/usr/bin/env python3
"""Every number the paper reports for its gate: the strict cost rule (a rewrite reaches the
classifier only if the estimated cost ratio original/rewrite exceeds 1), then the stack of XGBoost and
Qwen3-32B combined by a balanced logistic regression, with the combiner and the decline threshold (the
best MCC of the slower class) fitted on validation patterns. Writes data/gate/gate_summary.json and the
shared table paper/tables/rq4_gate.tex.

  held out by database  leave-one-database-out over the ten databases: XGBoost tuned inside each fold
                        (xgb_lodo.json "tuned_fold"), Qwen trained per fold (stack_cur/lodo/<d>.*.json);
                        the decisions are gate_decisions_lodo_stack.json's (gate_decisions_stack.py)
  held out by pattern   the 200 test patterns on all ten databases (2,000 queries): XGBoost tuned on that
                        split's validation patterns (xgb.json "tuned"), Qwen's held-out adapter
                        (qwen_<val|test>_ck934.json), combiner and threshold on the 1,000 validation queries
Scores: precision, recall and F1 of the declines as claims that a rewrite is slower; ROC-AUC and PR-AUC of
the gate's score (the stack's probability, 0 for a rewrite the cost rule declines) for the slower class;
slower rewrites left, real regressions left (> 10% and > 100 ms slower), productive rewrites (>= 1.5x)
declined, the geometric-mean speedup (a declined query counts 1x) and the total elapsed time.
  python3 experiments/gate/summarize_gate.py"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, json
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE); pass
import numpy as np, pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score, matthews_corrcoef
import gate_features as G, stack_common as SE

OUT = _loc(_OLD_HERE, "stack_cur"); TAU = 1.5
df = pd.read_parquet(G.OUT).set_index("qid")


def score(qids, keep, p):
    o, w = df.loc[qids, "o"].values, df.loc[qids, "w"].values; sp = o / w
    sl, prod, real = sp < 1, sp >= TAU, (sp < 0.9) & (w - o > 0.1)
    dec = ~keep; tp = int((sl & dec).sum()); fp = int((~sl & dec).sum()); fn = int((sl & keep).sum())
    P, R = tp / max(tp + fp, 1), tp / max(tp + fn, 1)
    return dict(n=len(qids), slower_n=int(sl.sum()), declined=int(dec.sum()), declined_pct=100 * dec.mean(),
                precision=P, recall=R, f1=2 * P * R / max(P + R, 1e-12), mcc=float(matthews_corrcoef(sl, dec)),
                roc_auc=float(roc_auc_score(sl, 1 - p)), pr_auc=float(average_precision_score(sl, 1 - p)), chance=float(sl.mean()),
                slower_left=fn, caught=tp, declined_slower=tp, real_n=int(real.sum()), real_left=int((real & keep).sum()),
                productive_n=int(prod.sum()), productive_declined=int((prod & dec).sum()), declined_not_slower=fp,
                gmean=float(np.exp(np.log(np.where(keep, sp, 1.0)).mean())), always_gmean=float(np.exp(np.log(sp).mean())),
                total_s=float(np.where(keep, w, o).sum()), always_total_s=float(w.sum()), original_total_s=float(o.sum()),
                regret_s=float((np.where(keep, w, o) - np.minimum(o, w)).sum()), always_regret_s=float((w - np.minimum(o, w)).sum()))


# ---- held out by database ----------------------------------------------------------------------
GD = json.load(open(_loc(_OLD_HERE, "gate_decisions_lodo_stack.json")))
q = [x["qid"] for x in GD["queries"]]; keep = np.array([x["rewrite"][0] for x in GD["queries"]])
passes = np.array([x["cost_rule_passes"] for x in GD["queries"]]); pst = np.array([x["p_stack"] for x in GD["queries"]])
gate_score = np.where(passes, pst, 0.0)
R = dict(database=score(q, keep, gate_score))
R["database"]["stack_only_roc_auc"] = float(roc_auc_score(df.loc[q, "o"].values / df.loc[q, "w"].values < 1, 1 - pst))
R["database"]["stack_only_pr_auc"] = float(average_precision_score(df.loc[q, "o"].values / df.loc[q, "w"].values < 1, 1 - pst))
sp = df.loc[q, "o"].values / df.loc[q, "w"].values; sl = sp < 1
R["database"]["declined_by_rule"] = int((~passes).sum()); R["database"]["declined_by_rule_slower"] = int((~passes & sl).sum())
R["database"]["declined_by_stack"] = int((passes & ~keep).sum()); R["database"]["declined_by_stack_slower"] = int((passes & ~keep & sl).sum())
missed = sl & keep; caught = sl & ~keep
R["database"]["near_noise_slower"] = int((sl & (sp >= 0.9)).sum()); R["database"]["near_noise_missed"] = int((missed & (sp >= 0.9)).sum())
R["database"]["caught_median"] = float(np.median(sp[caught])); R["database"]["missed_median"] = float(np.median(sp[missed]))
lt = df.loc[q, "like_terms"].astype(float).values; wide = lt > 200
R["database"]["thresholds"] = {d: next(x["threshold"] for x in GD["queries"] if x["dataset"] == d) for d in sorted({x["dataset"] for x in GD["queries"]})}
R["database"]["wide"] = dict(n=int(wide.sum()), slower=int((wide & sl).sum()), declined=int((wide & ~keep).sum()), declined_slower=int((wide & ~keep & sl).sum()))
# the components, each with and without the cost rule (same folds, combiner and thresholds)
XL = json.load(open(os.path.join(OUT, "xgb_lodo.json")))["tuned_fold"]
lab = lambda qs: (df.loc[qs, "o"] / df.loc[qs, "w"] >= G.TAU).astype(int).values
comp = {}
for d in sorted(XL):
    va, te = sorted(XL[d]["val"]), sorted(XL[d]["test"]); yv = lab(va)
    QV, QT = SE.qwen_probs(SE.qwen_lodo(d, "val")), SE.qwen_probs(SE.qwen_lodo(d, "test"))
    xv, xt = np.array([XL[d]["val"][x] for x in va]), np.array([XL[d]["test"][x] for x in te])
    qv, qt = np.array([QV[x] for x in va]), np.array([QT[x] for x in te])
    lr = LogisticRegression(class_weight="balanced").fit(np.c_[SE.logit(xv), SE.logit(qv)], yv)
    sv, st = lr.predict_proba(np.c_[SE.logit(xv), SE.logit(qv)])[:, 1], lr.predict_proba(np.c_[SE.logit(xt), SE.logit(qt)])[:, 1]
    rule = df.loc[te, "pd_log_cost_ratio"].values > 0
    for name, pv, pt in (("XGBoost", xv, xt), ("Qwen3-32B", qv, qt), ("stack", sv, st)):
        k = pt >= SE.best_threshold(pv, yv)
        for nm, kk, ps in ((name, k, pt), (name + " + cost rule", k & rule, np.where(rule, pt, 0.0))):
            c = comp.setdefault(nm, dict(q=[], k=[], p=[])); c["q"] += te; c["k"] += list(kk); c["p"] += list(ps)
R["database"]["components"] = {nm: {k: v for k, v in score(c["q"], np.array(c["k"]), np.array(c["p"])).items()
                                    if k in ("slower_left", "real_left", "declined", "productive_declined", "gmean", "total_s", "recall", "precision", "f1", "pr_auc", "roc_auc")}
                               for nm, c in comp.items()}
# where the two classifiers disagree (each at its own threshold, without the cost rule): the stack can beat
# both on both errors only if they err on different queries
_q = comp["XGBoost"]["q"]; assert _q == comp["Qwen3-32B"]["q"] == comp["stack"]["q"]
dX, dQ, dS = (~np.array(comp[n]["k"]) for n in ("XGBoost", "Qwen3-32B", "stack"))
_sp = df.loc[_q, "o"].values / df.loc[_q, "w"].values; _sl, _pr = _sp < 1, _sp >= TAU
_one = dX ^ dQ
R["database"]["agreement"] = dict(
    differ=int(_one.sum()), differ_pct=100 * float(_one.mean()),
    productive=dict(tree=int((dX & _pr).sum()), lm=int((dQ & _pr).sum()), both=int((dX & dQ & _pr).sum()),
                    one_model=int((_one & _pr).sum()), one_model_kept_by_stack=int((_one & _pr & ~dS).sum())),
    slower=dict(n=int(_sl.sum()), both=int((dX & dQ & _sl).sum()), tree_only=int((dX & ~dQ & _sl).sum()), lm_only=int((~dX & dQ & _sl).sum()),
                neither=int((~dX & ~dQ & _sl).sum()), one_model=int((_one & _sl).sum()), one_model_declined_by_stack=int((_one & _sl & dS).sum())))
# the same with the cost rule in front (the deployed gate): the three share the rule's declines and differ only
# on the rewrites it passes
_rule = df.loc[_q, "pd_log_cost_ratio"].values > 0
rX, rQ, rS = (~np.array(comp[n]["k"]) for n in ("XGBoost + cost rule", "Qwen3-32B + cost rule", "stack + cost rule"))
assert ((rX == (dX | ~_rule)).all() and (rQ == (dQ | ~_rule)).all() and (rS == (dS | ~_rule)).all())
_ro = rX ^ rQ; _pp, _ps = _rule & _pr, _rule & _sl
R["database"]["agreement_rule"] = dict(
    rule_declines=int((~_rule).sum()), rule_productive=int((~_rule & _pr).sum()), rule_slower=int((~_rule & _sl).sum()),
    passes=int(_rule.sum()), passes_slower=int(_ps.sum()), differ_passing_pct=100 * float(_ro[_rule].mean()), differ_all_pct=100 * float(_ro.mean()),
    productive=dict(tree=int((rX & _pp).sum()), lm=int((rQ & _pp).sum()), both=int((rX & rQ & _pp).sum()),
                    one_model=int((_ro & _pp).sum()), one_model_kept_by_stack=int((_ro & _pp & ~rS).sum()), stack=int((rS & _pp).sum())),
    slower=dict(both=int((rX & rQ & _ps).sum()), tree_only=int((rX & ~rQ & _ps).sum()), lm_only=int((~rX & rQ & _ps).sum()),
                neither=int((~rX & ~rQ & _ps).sum()), one_model=int((_ro & _ps).sum()), one_model_declined_by_stack=int((_ro & _ps & rS).sum())))
assert R["database"]["components"]["stack + cost rule"]["slower_left"] == R["database"]["slower_left"]
# ---- held out by pattern ------------------------------------------------------------------------
X = json.load(open(os.path.join(OUT, "xgb.json")))["tuned"]
QV, QT = SE.qwen_probs(SE.qwen_heldout("val")), SE.qwen_probs(SE.qwen_heldout("test"))
va, te = sorted(X["val"]), sorted(X["test"]); yv = lab(va)
xv, xt = np.array([X["val"][x] for x in va]), np.array([X["test"][x] for x in te])
qv, qt = np.array([QV[x] for x in va]), np.array([QT[x] for x in te])
lr = LogisticRegression(class_weight="balanced").fit(np.c_[SE.logit(xv), SE.logit(qv)], yv)
sv, st = lr.predict_proba(np.c_[SE.logit(xv), SE.logit(qv)])[:, 1], lr.predict_proba(np.c_[SE.logit(xt), SE.logit(qt)])[:, 1]
rule = df.loc[te, "pd_log_cost_ratio"].values > 0; thr_p = SE.best_threshold(sv, yv); kp = (st >= thr_p) & rule
R["pattern"] = score(te, kp, np.where(rule, st, 0.0)); R["pattern"]["patterns"] = len({df.loc[x, "pattern_id"] for x in te}); R["pattern"]["threshold"] = thr_p
json.dump(R, open(_loc(_OLD_HERE, "gate_summary.json"), "w"), indent=1)
# ---- the shared table -----------------------------------------------------------------------------
c = lambda v: f"{v:,}".replace(",", "{,}")
rows = []
for lab_, g in (("database", R["database"]), ("pattern", R["pattern"])):
    rows.append(f"{lab_} & {c(g['n'])} & {g['slower_n']} ({100 * g['slower_n'] / g['n']:.1f}\\%) & {c(g['declined'])} ({g['declined_pct']:.1f}\\%) & "
                f"{g['precision']:.3f} & {g['recall']:.3f} & {g['f1']:.3f} & {g['roc_auc']:.3f} & {g['pr_auc']:.3f} ({g['chance']:.3f}) & "
                f"{g['slower_left']} ({100 * g['slower_left'] / g['n']:.1f}\\%) & {c(g['productive_declined'])} of {c(g['productive_n'])} \\\\")
tex = ("\\begin{table*}[t]\\centering\\small\n"
       "\\caption{RQ4: the gate as a detector of slower rewrites, on queries it never saw in training.\n"
       "\\emph{Slower left}: slower rewrites the gate lets through; \\emph{productive}: reaching $1.5\\times$;\n"
       "ROC-AUC and PR-AUC rank by the gate's score (the stack's probability, $0$ where the cost rule declines), PR-AUC's chance level in brackets.}\n"
       "\\label{tab:pred}\n\\setlength{\\tabcolsep}{4.5pt}\n\\begin{tabular}{@{}lrrrcccccrr@{}}\n\\toprule\n"
       "Held out by & Test queries & Slower & Declined & Precision & Recall & F1 & ROC-AUC & PR-AUC (chance) & Slower left & Productive declined \\\\\n"
       "\\midrule\n" + "\n".join(rows) + "\n\\bottomrule\n\\end{tabular}\n\\end{table*}\n")
if os.path.isdir(_loc(_OLD_PROJ, "paper", "tables")):          # only where the paper sources are present
    open(_loc(_OLD_PROJ, "paper", "tables", "rq4_gate.tex"), "w").write(tex)
for k in ("database", "pattern"):
    g = R[k]; print(k, {x: (round(v, 3) if isinstance(v, float) else v) for x, v in g.items() if not isinstance(v, dict)})
print("components:"); [print(f"  {nm:24}", {k: (round(v, 3) if isinstance(v, float) else v) for k, v in d.items()}) for nm, d in R["database"]["components"].items()]
print(tex)
# ---- the full paper's table of the gate's parts (held out by database) ---------------------------
C = R["database"]["components"]
lines = []
for nm in ("XGBoost", "Qwen3-32B", "stack"):
    a, b = C[nm], C[nm + " + cost rule"]
    lines.append(f"{nm if nm != 'stack' else 'stack (both)'} & {a['roc_auc']:.3f} & {a['pr_auc']:.3f} & "
                 f"{a['precision']:.3f} & {a['recall']:.3f} & {a['slower_left']} & {a['real_left']} & {a['productive_declined']} & {a['gmean']:.2f}\\texttimes{{}} & {c(round(a['total_s']))} & "
                 f"{b['precision']:.3f} & {b['recall']:.3f} & {b['slower_left']} & {b['real_left']} & {b['productive_declined']} & {b['gmean']:.2f}\\texttimes{{}} & {c(round(b['total_s']))} \\\\")
g = R["database"]
parts = ("\\begin{table*}[t]\\centering\\small\n"
         "\\caption{RQ4: the gate taken apart, held out by database. Each classifier alone and the stack of both: how well its score ranks the slower rewrites (ROC-AUC and PR-AUC, against $0.5$ and $0.077$ for a random ranking), and, at its threshold without and with the cost rule in front, the precision and recall of its declines, the slower rewrites left (of $769$), the real regressions left (more than $10\\%$ and more than $100$\\,ms slower, of $412$), the productive rewrites declined (of $8{,}690$), the geometric-mean speedup and the total elapsed time of the $10{,}000$ queries. "
         f"Rewriting every query leaves all of them, at ${g['always_gmean']:.2f}\\times$ and ${c(round(g['always_total_s']))}$\\,s.}}\n"
         "\\label{tab:gate-parts}\n\\setlength{\\tabcolsep}{3pt}\\footnotesize\n\\begin{tabular}{@{}l cc @{\\hspace{8pt}} ccrrrrr @{\\hspace{8pt}} ccrrrrr@{}}\n\\toprule\n"
         "& \\multicolumn{2}{c}{score} & \\multicolumn{7}{c}{without the cost rule} & \\multicolumn{7}{c}{with the cost rule} \\\\\n\\cmidrule(lr){2-3}\\cmidrule(lr){4-10}\\cmidrule(l){11-17}\n"
         "classifier & ROC-AUC & PR-AUC & precision & recall & slower & real & productive & geo-mean & time (s) & precision & recall & slower & real & productive & geo-mean & time (s) \\\\\n\\midrule\n"
         + "\n".join(lines) + "\n\\bottomrule\n\\end{tabular}\n\\end{table*}\n")
if os.path.isdir(_loc(_OLD_PROJ, "paper", "tables")):
    open(_loc(_OLD_PROJ, "paper", "tables", "rq4_parts.tex"), "w").write(parts)
print(parts)
