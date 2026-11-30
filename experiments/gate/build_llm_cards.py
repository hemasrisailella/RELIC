#!/usr/bin/env python3
"""Data for the XGBoost / Qwen3-32B / stack comparison on the CURRENT campaign
(data/campaign, warm rewrite times from data/campaign), with the
current gate label: not slower = original time / rewrite time >= 1 (gate_full.TAU).

Split by PATTERN (every pattern's 10 queries stay together):
  test   the 200 patterns the paper holds out (data_mss.parquet _split == "test"), 2,000 queries
  val    100 patterns drawn (seed 20261127) from the other 800, 1,000 queries
  train  the remaining 700 patterns, 7,000 queries

Cards: the SQL Server card format of llm_common.build_card, built from this campaign:
original query, the deployed rewrite (first 2,000 chars, with its true LIKE count), Stage 1
verdict, index regime, the column profile and sampled selectivity of data_full.parquet (the
tree's own features), and the plan digests (plan_digest_mss.render / diff_text) of the stored
plans of the original and the deployed rewrite. Only compile-time content: every plan is checked
with plan_digest_mss.invariance_ok and every rendered text with leak_tokens.

  python3 experiments/gate/build_llm_cards.py      # -> data/gate/stack{split.json, cards_*.jsonl}
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, glob, html, random, re
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(2 ** 31 - 1)
os.environ.setdefault("RELIC_ENGINE", "sqlserver")
import pandas as pd
import relic.plan_digest as PD
import gate_features as G
from llm_common import SYSTEM_PROMPT, RW_SHOW

OUT = _loc(_OLD_HERE, "stack_cur"); os.makedirs(OUT, exist_ok=True)
RES = _loc(_OLD_PROJ, "sqlserver", "campaign_final")
OVH = _loc(_OLD_PROJ, "sqlserver", "overhead", "uncapped")
KINDS = json.load(open(_loc(_OLD_PROJ, "RELIC", "relic", "column_kinds.json")))
SEED = 20261127


def num(x):
    try:
        v = float(x)
        return "?" if v != v else (f"{v:.4g}" if abs(v) < 1e4 else f"{v:.1f}")
    except Exception:
        return "?"


def kind_of(ds, tbl, col):
    for k in (f"{ds}.{tbl}.{col}", f"{tbl}.{col}", col):
        if k in KINDS:
            return KINDS[k] if isinstance(KINDS[k], str) else KINDS[k].get("kind", "?")
    return "?"


def select_star(stmt):
    s = html.unescape(stmt or "")
    i = s.upper().find(" FROM ")
    return ("SELECT *" + s[i:]) if i >= 0 else s


def card(r, f, ovh, plans):
    tbl, col, rx = r["table"], r["column"], r["inst_regex"]
    idx = ("an index EXISTS on the column (B-tree; SQL Server has no trigram index, and an "
           "NVARCHAR(max) column admits none)" if r["regime"] == "windex" else "NO index on the column")
    full = ovh["rewrite"] if (ovh and ovh["matches_campaign"] == "true" and ovh["rewrite"]) else \
        select_star(re.search(r'StatementText="([^"]*)"', plans["rw_free"]).group(1))
    n_like = int(r["like_terms"] or 0)
    cut = len(full) > RW_SHOW
    shown = full[:RW_SHOW] + (f" ...[{len(full) - RW_SHOW:,} more chars]" if cut else "")
    xo, xw = plans["orig_free"], plans["rw_free"]
    assert PD.invariance_ok(xo) and PD.invariance_ok(xw), r["qid"]
    do, dw = PD.digest(xo), PD.digest(xw)
    ot, wt, dt = PD.render(do), PD.render(dw), PD.diff_text(do, dw)
    for t in (ot, wt, dt):
        assert not PD.leak_tokens(t), (r["qid"], PD.leak_tokens(t))
    ind = lambda t: "\n".join("  " + x for x in t.splitlines())
    yes = lambda v: "Yes" if v == "True" else "No"
    lines = [
        f"Original query: select * from {tbl} where regexp_like({col},'{rx}')",
        f"LIKE rewrite (query as executed): {shown}",
        f"Rewrite SCALE: like_terms={n_like} (counted in the executed query), "
        f"alternation_count={int(f['lib_alternation_count'])}, rewrite_text_length={len(full)} chars (a large "
        f"term count => OR-of-LIKE explosion, which usually REGRESSES)."
        + (f" The query text above is cut at {RW_SHOW} chars; the counts are for the full query." if cut else ""),
        f"Translatability: {r['status']};  Index regime: {idx}.",
        f"Column stats: kind={kind_of(r['dataset'], tbl, col)}, rows={num(f['col_reltuples'])}, "
        f"avg_len={num(f['col_avg_len'])}, alphabet={num(f['col_alphabet'])}, entropy={num(f['col_char_entropy'])}, "
        f"n_distinct={num(f['col_n_distinct'])}.",
        f"Sampled regex selectivity on column: {num(f['sample_regex_sel'])}; "
        f"pattern mean-trigram-freq={num(f['mean_trigram_freq'])}.",
        f"ORIGINAL plan (regexp_like), estimated: index_used={yes(r['orig_free_idx'])}",
        ind(ot),
        f"REWRITE plan (LIKE), estimated: index_used={yes(r['rw_free_idx'])}",
        ind(wt),
        dt,
    ]
    return "\n".join(lines)


def main():
    df = pd.read_parquet(G.OUT).set_index("qid")
    camp = {r["qid"]: r for f in glob.glob(os.path.join(RES, "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}
    ovh = {r["qid"]: r for f in glob.glob(os.path.join(OVH, "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}
    plans = {}
    for f in glob.glob(os.path.join(RES, "plans", "*.jsonl")):
        for line in open(f, encoding="utf-8"):
            d = json.loads(line); plans[d["qid"]] = d["plans"]
    old = pd.read_parquet(_loc(_OLD_HERE, "data_mss.parquet"))
    test_pat = sorted(set(old.loc[old["_split"] == "test", "pattern_id"]))
    pats = sorted({r["pattern_id"] for r in camp.values()})
    rest = [p for p in pats if p not in set(test_pat)]
    val_pat = sorted(random.Random(SEED).sample(rest, 100))
    split = {"test": test_pat, "val": val_pat, "train": sorted(set(rest) - set(val_pat)), "seed": SEED}
    json.dump(split, open(os.path.join(OUT, "split.json"), "w"), indent=0)
    which = {p: s for s in ("test", "val", "train") for p in split[s]}
    fh = {s: open(os.path.join(OUT, f"cards_{s}.jsonl"), "w") for s in ("train", "val", "test")}
    n, mx, lab = {s: 0 for s in fh}, {s: 0 for s in fh}, {s: 0 for s in fh}
    for i, q in enumerate(sorted(camp)):
        r = camp[q]; f = df.loc[q]; s = which[r["pattern_id"]]
        label = int(f["o"] / f["w"] >= G.TAU)
        prompt = SYSTEM_PROMPT + "\n\n" + card(r, f, ovh.get(q), plans[q])
        fh[s].write(json.dumps({"prompt": prompt, "answer": json.dumps({"beneficial": bool(label)}), "idx": i,
                                "dataset": r["dataset"], "index_state": r["regime"], "qid": q,
                                "pattern_id": r["pattern_id"], "label": label}) + "\n")
        n[s] += 1; mx[s] = max(mx[s], len(prompt)); lab[s] += label
    for s in fh:
        fh[s].close()
        print(f"{s:5}: {n[s]:5} cards, not-slower share {lab[s] / n[s]:.3f}, longest prompt {mx[s]:,} chars")
    print("leak checks: invariance_ok on every plan, leak_tokens on every rendered digest -- all passed")


if __name__ == "__main__":
    main()
