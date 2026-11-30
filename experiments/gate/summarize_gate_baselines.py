#!/usr/bin/env python3
"""The gate's evaluation on the re-measured SQL Server campaign: always-rewrite versus the XGBoost gate.

Everything the gate's evaluation reports, from data/gate/features.parquet (built by gate_full.py build):
  * reference policies (never / always / oracle) and the regret budget
  * cheap rules: LIKE-term caps, the optimizer's cost ratio, "original plan is parallel"
  * the gate under BOTH protocols -- held-out patterns (the 200 patterns the v3 split held
    out, so train and test share databases) and leave-one-dataset-out -- 10 seeds each
  * per-database LODO table, feature-group ablations, classification scorecard
  * the gate's task is to catch slower rewrites: label = speedup >= G.TAU (1), the rare
    slower class up-weighted (G.balanced), rewrite iff P(not slower) >= G.THRESHOLD (0.5);
    ablations without the class weights and with the label speedup >= 1.5
  * staleness: the same XGBoost trained on the OLD campaign (data_mss.parquet, cold runs,
    pre-bracket rewrites, pre-CU10 engine) applied unchanged to the new one
  * gate overhead: compiling the original as well (CompileTime from the stored plans)

  nice -n 19 python3 experiments/gate/summarize_gate_baselines.py      ->  data/gate/gate_baselines.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
_OLD_HERE_UP1 = ""  # where HERE_UP1 pointed in the working tree
import os, sys, json
import numpy as np, pandas as pd
from scipy.stats import spearmanr
from sklearn.metrics import (matthews_corrcoef, roc_auc_score, accuracy_score, f1_score,
                             average_precision_score)
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.impute import SimpleImputer
from sklearn.preprocessing import StandardScaler
from sklearn.model_selection import GroupKFold
import csv as _csv
from xgboost import XGBClassifier

HERE = os.path.dirname(os.path.abspath(__file__)); pass
import gate_features as G

TAU, THR, SEEDS = G.TAU, G.THRESHOLD, G.SEEDS


def logreg(seed):
    return make_pipeline(SimpleImputer(strategy="median"), StandardScaler(),
                         LogisticRegression(max_iter=5000, random_state=seed))


def xgb(seed):
    return XGBClassifier(n_estimators=400, max_depth=6, learning_rate=0.05, subsample=0.8,
                         colsample_bytree=0.8, min_child_weight=5, reg_lambda=1.0,
                         eval_metric="logloss", tree_method="hist", n_jobs=4, random_state=seed)


def main():
    df = pd.read_parquet(G.OUT)
    X = G.matrix(df); cols = list(X.columns)
    o, w = df["o"].values, df["w"].values
    ds, pid = df["dataset"].values, df["pattern_id"].values
    ovh = df["gate_overhead_s"].fillna(0).values
    y = (o / w >= TAU).astype(int)
    orc = np.minimum(o, w).sum(); alw = w.sum(); nev = o.sum()
    R = dict(n=int(len(df)), tau=TAU, threshold=THR, seeds=SEEDS)
    pct = lambda t, base=orc: 100 * (t - base) / base
    R["reference"] = dict(never=nev, always=alw, oracle=orc, regret_budget=alw - orc,
                          captured_by_always_pct=100 * (nev - alw) / (nev - orc),
                          n_regress=int((w > o).sum()), n_clear_tau=int((o / w >= 1.5).sum()),
                          gate_overhead_s=float(ovh.sum()),
                          mean_orig_s=float(o.mean()), mean_rw_s=float(w.mean()))
    print(json.dumps(R["reference"], indent=1))

    # ---- cheap rules ---------------------------------------------------------------
    rules = {}
    lt = df["like_terms"].values
    for cap in (4, 16, 64, 128, 256):
        t = np.where(lt > cap, o, w).sum(); rules[f"decline if LIKE terms > {cap}"] = t
    cr = np.exp(df["pd_log_cost_ratio"].fillna(0).values * np.log(10))   # 10^(log o - log r)
    rules["rewrite iff est. cost(orig)/cost(rw) > 1"] = np.where(cr > 1, w, o).sum()
    rules["decline if original plan is parallel"] = np.where(df["pd_o_parallel"].values > 0, o, w).sum()
    R["rules"] = {k: dict(total=float(v), regret_pct=pct(v)) for k, v in rules.items()}
    R["cost_ratio_spearman"] = float(spearmanr(cr, o / w).correlation)
    print("\ncheap rules:"); [print(f"  {k:46} {pct(v):+7.2f}%") for k, v in rules.items()]
    print(f"  Spearman(cost ratio, speedup) = {R['cost_ratio_spearman']:.3f}")

    # ---- gate: two protocols ---------------------------------------------------------
    old = pd.read_parquet(_loc(_OLD_HERE, "data_mss.parquet"))
    test_pat = set(old.loc[old["_split"] == "test", "pattern_id"])
    te_mask = np.isin(pid, list(test_pat))
    lib = {r["pattern_id"]: r["family"] for r in _csv.DictReader(open(_loc(_OLD_HERE_UP1, "pattern_library", "pattern_library_v2.csv"), encoding="utf-8"))}
    fam = np.array([lib.get(x, x) for x in pid])

    def run(protocol, use_cols, weighted=False, model="xgb", tau=None, balance=True):
        Xv = X[use_cols].values; yt = y if tau is None else (o / w >= tau).astype(int)
        totals, probs_all = [], []
        for seed in SEEDS:
            prob = np.full(len(df), np.nan)
            if protocol == "pattern":
                folds = [(~te_mask, te_mask)]
            elif protocol == "family":
                folds = [(np.isin(np.arange(len(df)), tr), np.isin(np.arange(len(df)), te))
                         for tr, te in GroupKFold(n_splits=5).split(Xv, y, fam)]
            else:
                folds = [(ds != d, ds == d) for d in sorted(set(ds))]
            for tr, te in folds:
                m = (logreg(seed) if model == "logreg" else xgb(seed))
                sw = np.abs(o - w)[tr] if weighted else (G.balanced(yt[tr]) if balance else None)
                if model == "logreg":
                    m.fit(Xv[tr], yt[tr], logisticregression__sample_weight=sw)
                else:
                    m.fit(Xv[tr], yt[tr], sample_weight=sw)
                prob[te] = m.predict_proba(Xv[te])[:, 1]
            probs_all.append(prob)
            scope = te_mask if protocol == "pattern" else np.ones(len(df), bool)
            totals.append(np.where(prob[scope] >= THR, w[scope], o[scope]).sum())
        return np.array(totals), probs_all

    def summarise(name, protocol, use_cols, weighted=False, model="xgb", tau=None, balance=True):
        tot, probs = run(protocol, use_cols, weighted, model, tau, balance)
        scope = te_mask if protocol == "pattern" else np.ones(len(df), bool)
        so, sw_, ov = o[scope], w[scope], ovh[scope]
        s_orc, s_alw = np.minimum(so, sw_).sum(), sw_.sum()
        mu = tot.mean()
        # rewrites the gate keeps, averaged over the seeds like every other figure
        dec = np.mean([(p[scope] >= THR).mean() for p in probs])
        out = dict(protocol=protocol, n=int(scope.sum()), n_features=len(use_cols),
                   oracle=float(s_orc), always=float(s_alw), never=float(so.sum()),
                   gate_mean=float(mu), gate_seeds=[float(x) for x in tot],
                   always_regret=float(s_alw - s_orc), gate_regret=float(mu - s_orc),
                   gap_recovered_pct=float(100 * (s_alw - mu) / (s_alw - s_orc)),
                   gap_recovered_range=[float(100 * (s_alw - t) / (s_alw - s_orc)) for t in (tot.max(), tot.min())],
                   regret_pct_always=float(100 * (s_alw - s_orc) / s_orc),
                   regret_pct_gate=float(100 * (mu - s_orc) / s_orc),
                   regret_pct_gate_with_overhead=float(100 * (mu + ov.sum() - s_orc) / s_orc),
                   declined_pct=float(100 * (1 - dec)),
                   gap_recovered_median=float(np.median([100 * (s_alw - t) / (s_alw - s_orc) for t in tot])),
                   mcc=float(np.mean([matthews_corrcoef(y[scope], (p[scope] >= 0.5).astype(int)) for p in probs])),
                   auc=float(np.mean([roc_auc_score(y[scope], p[scope]) for p in probs])),
                   acc=float(np.mean([accuracy_score(y[scope], (p[scope] >= 0.5).astype(int)) for p in probs])),
                   f1=float(np.mean([f1_score(y[scope], (p[scope] >= 0.5).astype(int)) for p in probs])),
                   majority_acc=float(max(y[scope].mean(), 1 - y[scope].mean())),
                   pr_auc_minority=float(np.mean([average_precision_score(1 - y[scope], 1 - p[scope])
                                                  for p in probs])),
                   minority_rate=float(1 - y[scope].mean()))
        out.update(slower_card(probs, scope))
        if protocol == "lodo":
            per = {}
            for d in sorted(set(ds)):
                m_ = ds == d
                gate_d = np.mean([np.where(p[m_] >= THR, w[m_], o[m_]).sum() for p in probs])
                per[d] = dict(always=float(w[m_].sum()), gate=float(gate_d),
                              oracle=float(np.minimum(o[m_], w[m_]).sum()))
            out["per_db"] = per
        print(f"  {name:52} regret always {out['regret_pct_always']:+6.2f}%  gate {out['regret_pct_gate']:+6.2f}%"
              f"  recovers {out['gap_recovered_pct']:5.1f}% [{out['gap_recovered_range'][0]:.1f}..{out['gap_recovered_range'][1]:.1f}]"
              f"  MCC {out['mcc']:.3f} AUC {out['auc']:.3f}  declines {out['declined_pct']:.1f}%")
        return out

    def slower_card(probs, scope):
        """The decisions as a detector of slower rewrites: a decline is a positive prediction."""
        so, sw_ = o[scope], w[scope]; slow = sw_ > so; pays = so / sw_ >= 1.5
        rows = []
        for p in probs:
            d = p[scope] < THR; tp = int((d & slow).sum())
            pr = tp / d.sum() if d.sum() else float("nan"); rc = tp / slow.sum()
            rows.append((pr, rc, 2 * pr * rc / (pr + rc) if tp else 0.0, int((~d & slow).sum()),
                         int((d & pays).sum()), float((sw_ - so)[d & slow].sum()),
                         float((so - sw_)[d & ~slow].sum())))
        a = np.array(rows, float)
        return dict(slower_n=int(slow.sum()), pays_n=int(pays.sum()),
                    slower_p=float(a[:, 0].mean()), slower_r=float(a[:, 1].mean()), slower_f1=float(a[:, 2].mean()),
                    slower_p_range=[float(a[:, 0].min()), float(a[:, 0].max())],
                    slower_r_range=[float(a[:, 1].min()), float(a[:, 1].max())],
                    slower_left=float(a[:, 3].mean()), declined_paying_n=float(a[:, 4].mean()),
                    saved_on_declined_slower_s=float(a[:, 5].mean()),
                    forfeited_on_declined_other_s=float(a[:, 6].mean()))

    grp = G.GROUPS
    plan_cols = [c for c in cols if grp["plan"](c)]
    no_plan = [c for c in cols if not grp["plan"](c)]
    no_sel = [c for c in cols if not grp["sampled_sel"](c)]
    print(f"\ngate (XGBoost, label speedup >= {TAU}, balanced, threshold {THR}, mean of 10 seeds):")
    R["gate"] = {
        "held-out patterns": summarise("held-out patterns, all features", "pattern", cols),
        "lodo": summarise("leave-one-dataset-out, all features", "lodo", cols),
        "lodo plan only": summarise("LODO, plan-digest features only", "lodo", plan_cols),
        "lodo no plan": summarise("LODO, without plan features", "lodo", no_plan),
        "lodo no sampled selectivity": summarise("LODO, without sampled selectivity", "lodo", no_sel),
        "lodo logistic regression": summarise("LODO, logistic regression, all features", "lodo", cols, model="logreg"),
        "lodo unweighted": summarise("LODO, without the class weights", "lodo", cols, balance=False),
        "lodo label tau 1.5": summarise("LODO, label speedup >= 1.5 instead", "lodo", cols, tau=1.5),
        "family hold-out": summarise("held out by template family (5 folds)", "family", cols),
    }

    # ---- staleness: train on the OLD campaign, apply to the new -------------------------
    shared = [c for c in cols if c in old.columns]
    Xo = old[shared].apply(pd.to_numeric, errors="coerce").astype(float).values
    yo = (old["cold_speedup"].astype(float).values >= TAU).astype(int)   # same label as the gate
    tots, aucs, mccs, sprobs = [], [], [], []
    for seed in SEEDS:
        m = xgb(seed).fit(Xo, yo, sample_weight=G.balanced(yo))
        p = m.predict_proba(X[shared].values)[:, 1]; sprobs.append(p)
        tots.append(np.where(p >= THR, w, o).sum()); aucs.append(roc_auc_score(y, p))
        mccs.append(matthews_corrcoef(y, (p >= THR).astype(int)))
    tots = np.array(tots)
    R["stale"] = dict(n_shared_features=len(shared), gate_mean=float(tots.mean()),
                      regret_pct=pct(tots.mean()),
                      gap_recovered_pct=float(100 * (alw - tots.mean()) / (alw - orc)),
                      auc=float(np.mean(aucs)), mcc=float(np.mean(mccs)),
                      declined_pct=float(100 * np.mean([(p < THR).mean() for p in sprobs])),
                      **slower_card(sprobs, np.ones(len(df), bool)))
    print(f"\nstale gate (trained on the old campaign, {len(shared)} shared features): "
          f"regret {R['stale']['regret_pct']:+.2f}%  recovers {R['stale']['gap_recovered_pct']:.1f}%  AUC {R['stale']['auc']:.3f}")

    json.dump(R, open(_loc(_OLD_HERE, "gate_baselines.json"), "w"), indent=1)
    print("\nwrote data/gate/gate_baselines.json")


if __name__ == "__main__":
    main()
