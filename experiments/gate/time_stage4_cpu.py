#!/usr/bin/env python3
"""CPU cost per query of the paper's Stage 4 beyond Stage 3 (the GPU part, Qwen3-32B scoring a card, is
timed on the GPU box by score_timing.py). Measured on this machine (Xeon E5-1660 v4), one thread.

  cost rule  compare the estimated cost ratio with 1 (pd_log_cost_ratio > 0)
  tree       the fold's ten XGBoost models -- the settings tuned inside the fold (stack_cur/xgb_fold_search.json),
             seeds 0-9, trained here on the fold's 8,100 training queries -- predict_proba on the row of each of
             the fold's 1,000 test queries, n_jobs=1, as in the evaluated gate
  card       render the card Qwen reads from the two plan digests Stage 3 has already built
             (plan_digest_mss.render / diff_text and the card's text lines; the digests themselves are
             Stage 3's work and are not timed again)
  combine    the logistic regression on the two log-odds
Also the training time of one such model, per fold, with 8 threads.
  python3 experiments/gate/time_stage4_cpu.py   -> data/gate/stack/stage4_cpu_timing.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, glob, time, re
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE); pass
csv.field_size_limit(sys.maxsize)
import numpy as np, pandas as pd
from xgboost import XGBClassifier
from sklearn.linear_model import LogisticRegression
import gate_features as G, relic.plan_digest as PD, build_llm_cards as SP, tune_xgboost_heldout_patterns as SX

OUT = _loc(_OLD_HERE, "stack_cur")
FOLD = {d: v["chosen"] for d, v in json.load(open(os.path.join(OUT, "xgb_fold_search.json")))["folds"].items()}
df = pd.read_parquet(G.OUT); X = G.matrix(df); Xv = X.values.astype(np.float32)
y = (df["o"] / df["w"] >= G.TAU).astype(int).values; qid = df["qid"].values


split = json.load(open(os.path.join(OUT, "split.json"))); val = set(split["val"])
models, train_s = {}, {}
for d, cfg in FOLD.items():
    te = (df["dataset"] == d).values; tr = (~te) & ~df["pattern_id"].isin(val).values
    ms = []
    for s_ in range(10):
        m = SX.model(cfg, s_); m.set_params(n_jobs=8); t0 = time.perf_counter()
        m.fit(Xv[tr], y[tr], sample_weight=SX.weights(y[tr], cfg["weight"])); dt = time.perf_counter() - t0
        if s_ == 0: train_s[d] = dt
        m.set_params(n_jobs=1); ms.append(m)
    models[d] = ms
    print(f"fold {d}: 10 models trained, one in {train_s[d]:.2f}s", flush=True)
lr = LogisticRegression(class_weight="balanced").fit(np.random.RandomState(0).randn(200, 2), np.random.RandomState(1).randint(0, 2, 200))

camp = {r["qid"]: r for f in glob.glob(_loc(_OLD_PROJ, "sqlserver", "campaign_final", "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}
ovh = {r["qid"]: r for f in glob.glob(_loc(_OLD_PROJ, "sqlserver", "overhead", "uncapped", "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}
plans = {}
for f in glob.glob(_loc(_OLD_PROJ, "sqlserver", "campaign_final", "plans", "*.jsonl")):
    for line in open(f, encoding="utf-8"):
        d = json.loads(line); plans[d["qid"]] = d["plans"]
fidx = df.set_index("qid")
rows = []
for i in range(len(df)):
    q = qid[i]; x = Xv[i:i + 1]; r = camp[q]; f = fidx.loc[q]; o = ovh.get(q)
    t0 = time.perf_counter(); passes = float(df["pd_log_cost_ratio"].iat[i]) > 0; t_rule = time.perf_counter() - t0
    ms = models[df["dataset"].iat[i]]
    t0 = time.perf_counter(); p = sum(m.predict_proba(x)[0, 1] for m in ms) / len(ms); t_tree = time.perf_counter() - t0
    do, dw = PD.digest(plans[q]["orig_free"]), PD.digest(plans[q]["rw_free"])          # Stage 3's digests, not timed
    t0 = time.perf_counter()
    ot, wt, dt = PD.render(do), PD.render(dw), PD.diff_text(do, dw)
    full = o["rewrite"] if (o and o["matches_campaign"] == "true" and o["rewrite"]) else \
        SP.select_star(re.search(r'StatementText="([^"]*)"', plans[q]["rw_free"]).group(1))
    n_like = int(r["like_terms"] or 0); cut = len(full) > SP.RW_SHOW
    shown = full[:SP.RW_SHOW] + (f" ...[{len(full) - SP.RW_SHOW:,} more chars]" if cut else "")
    idx = ("an index EXISTS on the column (B-tree; SQL Server has no trigram index, and an "
           "NVARCHAR(max) column admits none)" if r["regime"] == "windex" else "NO index on the column")
    ind = lambda t: "\n".join("  " + x for x in t.splitlines()); yes = lambda v: "Yes" if v == "True" else "No"
    txt = SP.SYSTEM_PROMPT + "\n\n" + "\n".join([
        f"Original query: select * from {r['table']} where regexp_like({r['column']},'{r['inst_regex']}')",
        f"LIKE rewrite (query as executed): {shown}",
        f"Rewrite SCALE: like_terms={n_like} (counted in the executed query), alternation_count={int(f['lib_alternation_count'])}, "
        f"rewrite_text_length={len(full)} chars (a large term count => OR-of-LIKE explosion, which usually REGRESSES)."
        + (f" The query text above is cut at {SP.RW_SHOW} chars; the counts are for the full query." if cut else ""),
        f"Translatability: {r['status']};  Index regime: {idx}.",
        f"Column stats: kind={SP.kind_of(r['dataset'], r['table'], r['column'])}, rows={SP.num(f['col_reltuples'])}, "
        f"avg_len={SP.num(f['col_avg_len'])}, alphabet={SP.num(f['col_alphabet'])}, entropy={SP.num(f['col_char_entropy'])}, "
        f"n_distinct={SP.num(f['col_n_distinct'])}.",
        f"Pattern mean-trigram-freq={SP.num(f['mean_trigram_freq'])}.",          # the card without the sampled selectivity (cards_nosel.py)
        f"ORIGINAL plan (regexp_like), estimated: index_used={yes(r['orig_free_idx'])}", ind(ot),
        f"REWRITE plan (LIKE), estimated: index_used={yes(r['rw_free_idx'])}", ind(wt), dt])
    t_card = time.perf_counter() - t0
    t0 = time.perf_counter(); lr.predict_proba(np.array([[np.log(p / (1 - p + 1e-12) + 1e-12), 0.0]])); t_comb = time.perf_counter() - t0
    rows.append(dict(qid=q, dataset=df["dataset"].iat[i], cost_rule_passes=bool(passes), rule_s=t_rule, tree_s=t_tree, card_s=t_card,
                     combine_s=t_comb, card_chars=len(txt)))
    if (i + 1) % 1000 == 0: print(f"  {i + 1}/{len(df)}", flush=True)
med = lambda k: float(np.median([r[k] for r in rows]))
summ = dict(train_one_model_s=train_s, fold_configs=FOLD, n=len(rows), passes=sum(r["cost_rule_passes"] for r in rows),
            median_s={k: med(k) for k in ("rule_s", "tree_s", "card_s", "combine_s")},
            total_s_all={k: float(sum(r[k] for r in rows)) for k in ("rule_s", "tree_s", "card_s", "combine_s")},
            total_s_passing={k: float(sum(r[k] for r in rows if r["cost_rule_passes"])) for k in ("tree_s", "card_s", "combine_s")})
json.dump(dict(summary=summ, rows=rows), open(os.path.join(OUT, "stage4_cpu_timing.json"), "w"))
print(json.dumps(summ, indent=1))
