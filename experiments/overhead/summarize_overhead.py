#!/usr/bin/env python3
"""Summarise the overhead runs (experiments/overhead/measure_stages.py, overhead_capsweep.sh) into
data/overhead/overhead_summary.json and print the tables.

Per query:  always-rewrite overhead = Stage 1 + Stage 2;  gated = Stages 1-4, where Stage 3 is
the two compiles plus the feature build. A query Stage 1 cannot rewrite pays Stage 1 only.
Stage 4 is the paper's gate (2026-11-29): the cost rule for every rewritten query and, for the queries
whose estimated cost ratio exceeds 1, the fold's ten tuned trees, the card and the combiner
(data/gate/stack/stage4_cpu_timing.json, this machine, one thread) and Qwen3-32B scoring the card on
one A100 (data/gate/stack/timing/qwen_card_timing.json, per card). The old single-tree time
(stage4_s of the overhead run) is kept as s4_xgb.
Features (2026-11-29): the gate no longer uses the sampled selectivity, so Stage 3's feature step is the one
re-timed without it (overhead_features_nosel.py -> overhead/features_nosel.json, features_nosel_s); the
overhead run's own feature time (s3_features_s) included it and is kept as s3_features_measured. Qwen's
per-card time is on the cards without it (stack_cur/timing_nosel/qwen_card_timing.json).
Cap K:      Stage 1 from cap<K>/stage1 (every query); Stages 2-3 from cap<K>/changed for the
            queries the cap changed, from the uncapped run for the rest (Stages 2-4 depend
            only on Stage 1's output). Stage 4 of a query the cap still rewrites is the uncapped
            query's (a cap shortens the rewrite the gate reads), and so is its feature step; one it
            leaves unrewritten pays none.
Context:    the original's campaign elapsed time (data/campaign orig_free_s).

  python3 experiments/overhead/summarize_overhead.py
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, csv, glob, json, sys, statistics as st, collections
pass
import re


def _scan(e):
    """(index, char, paren depth, inside a string literal) over a SQL expression."""
    depth, q, i, n = 0, False, 0, len(e)
    while i < n:
        ch = e[i]
        if q:
            if ch == "'" and i + 1 < n and e[i + 1] == "'":
                yield i, ch, depth, True; yield i + 1, ch, depth, True; i += 2; continue
            if ch == "'":
                q = False
            yield i, ch, depth, True
        elif ch == "'":
            q = True; yield i, ch, depth, True
        else:
            if ch == "(":
                depth += 1
            yield i, ch, depth, False
            if ch == ")":
                depth -= 1
        i += 1


def likes(e):
    """Number of LIKE predicates outside string literals (the word 'like' in a pattern is not one)."""
    return len(re.findall(r"\bLIKE\b", "".join(" " if inq else ch for _i, ch, _d, inq in _scan(e or "")), re.I))
HERE = os.path.dirname(os.path.abspath(__file__)); O = _loc(_OLD_HERE, "overhead")
csv.field_size_limit(sys.maxsize)
CAPS = [1, 4, 10, 50, 64, 100, 150, 200]
S3 = ("s3_compile_orig_s", "s3_compile_rw_s", "s3_features_s")


def load(d):
    return {r["qid"]: r for f in glob.glob(os.path.join(d, "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}


def f(r, k):
    try:
        return float(r.get(k) or 0)
    except ValueError:
        return 0.0


PROJ = os.path.dirname(HERE)
CPU4 = {r["qid"]: r for r in json.load(open(_loc(_OLD_PROJ, "modeling", "stack_cur", "stage4_cpu_timing.json")))["rows"]}
LM4 = {r["qid"]: r["seconds"] for r in json.load(open(_loc(_OLD_PROJ, "modeling", "stack_cur", "timing_nosel", "qwen_card_timing.json")))["rows"]}
FN = {r["qid"]: r["features_nosel_s"] for r in json.load(open(os.path.join(O, "features_nosel.json")))["rows"]}


def stages(r):
    rewritten = r["status"] in ("complete", "partial")
    s = dict(s1=f(r, "stage1_s"), s2=f(r, "stage2_s"), s4_xgb=f(r, "stage4_s"),
             s3_compile_orig=f(r, "s3_compile_orig_s"), s3_compile_rw=f(r, "s3_compile_rw_s"),
             s3_features=FN[r["qid"]] if rewritten else 0.0, s3_features_measured=f(r, "s3_features_s"))
    s["s3"] = s["s3_compile_orig"] + s["s3_compile_rw"] + s["s3_features"]
    c = CPU4[r["qid"]]; go = rewritten and c["cost_rule_passes"]
    s["s4_rule"] = c["rule_s"] if rewritten else 0.0
    s["s4_tree"] = c["tree_s"] if go else 0.0
    s["s4_card"] = c["card_s"] + c["combine_s"] if go else 0.0
    s["s4_lm"] = LM4[r["qid"]] if go else 0.0
    s["s4"] = s["s4_rule"] + s["s4_tree"] + s["s4_card"] + s["s4_lm"]
    s["always"] = s["s1"] + s["s2"]; s["gated"] = s["always"] + s["s3"] + s["s4"]
    return s


def dist(v):
    v = sorted(v); n = len(v)
    q = lambda p: v[min(n - 1, int(round(p * (n - 1))))]
    return dict(n=n, mean=st.mean(v), median=q(0.5), p95=q(0.95), p99=q(0.99), max=v[-1], total=sum(v))


def main():
    U = load(os.path.join(O, "uncapped"))
    camp = {r["qid"]: r for f_ in glob.glob(_loc(_OLD_HERE, "campaign_final", "*.csv"))
            for r in csv.DictReader(open(f_, encoding="utf-8"))}
    meta = json.load(open(os.path.join(O, "uncapped", "run_meta.json")))
    S = {q: stages(r) for q, r in U.items()}
    out = dict(n=len(U), errors=sum(1 for r in U.values() if r["error"]),
               differ_from_campaign=dict(collections.Counter(r["dataset"] for r in U.values() if r["matches_campaign"] == "false")))
    out["per_stage"] = {k: dist([s[k] for s in S.values()]) for k in
                        ("s1", "s2", "s3", "s3_compile_orig", "s3_compile_rw", "s3_features", "s3_features_measured", "s4_rule", "s4_tree", "s4_card", "s4_lm", "s4", "s4_xgb", "always", "gated")}
    out["stage4_reaches_classifier"] = sum(1 for q in U if U[q]["status"] in ("complete", "partial") and CPU4[q]["cost_rule_passes"])
    out["by_status"] = {st_: {k: dist([S[q][k] for q in U if U[q]["status"] == st_]) for k in ("always", "gated")}
                        for st_ in sorted({r["status"] for r in U.values()})}
    out["by_dataset"] = {ds: {k: dist([S[q][k] for q in U if U[q]["dataset"] == ds]) for k in ("always", "gated")}
                         for ds in sorted({r["dataset"] for r in U.values()})}
    wide = collections.defaultdict(list)
    for q, r in U.items():
        lt = likes(r["rewrite"]) if r["rewrite"] else 0
        b = "1" if lt <= 1 else "2-4" if lt <= 4 else "5-10" if lt <= 10 else "11-50" if lt <= 50 else "51-200" if lt <= 200 else ">200"
        wide[b].append(q)
    out["by_like_terms"] = {b: {k: dist([S[q][k] for q in qs]) for k in ("always", "gated")} for b, qs in wide.items()}
    orig = [max(f(camp[q], "orig_free_s"), 0.001) for q in U]
    out["original_runtime"] = dist(orig)
    out["overhead_over_original"] = {k: dict(median=st.median(S[q][k] / max(f(camp[q], "orig_free_s"), 0.001) for q in U),
                                             total=sum(S[q][k] for q in U) / sum(orig)) for k in ("always", "gated")}
    out["columns_once"] = {c: dict(v, total_s=v["profile_s"] + v["sample_s"]) for c, v in meta.get("columns", {}).items()}
    out["uncapped_widest"] = max(likes(r["rewrite"]) for r in U.values() if r["rewrite"])
    out["matches_campaign"] = sum(1 for r in U.values() if r["matches_campaign"] == "true")
    out["features_max_qid"] = max(U, key=lambda q: S[q]["s3_features"])
    # ---- caps: expansion caps (cap<K>) and true LIKE caps (likecap<K>) -----------------
    caps_out = {}                      # the cap sweeps, written apart from the uncapped summary
    for fam, prefix in (("caps", "cap"), ("like_caps", "likecap")):
        caps_out[fam] = {}
        for K in CAPS:
            d1, dc = os.path.join(O, f"{prefix}{K}", "stage1"), os.path.join(O, f"{prefix}{K}", "changed")
            if not os.path.exists(os.path.join(dc, "run_meta.json")):
                continue
            C1, CC = load(d1), load(dc)
            changed = set(json.load(open(os.path.join(O, f"{prefix}{K}", "changed_qids.json"))))
            per, status, widest = {}, collections.Counter(), 0
            for q in U:
                if q in changed:
                    r = CC[q]
                else:
                    r = dict(U[q]); r["stage1_s"] = C1[q]["stage1_s"]
                per[q] = stages(r); status[r["status"]] += 1
                if r["status"] in ("complete", "partial"):
                    widest = max(widest, likes(r["rewrite"]))
            caps_out[fam][K] = dict(changed=len(changed), status=dict(status), widest_like_terms=widest,
                               errors=sum(1 for q in changed if CC[q]["error"]),
                               **{k: dist([s_[k] for s_ in per.values()]) for k in ("s1", "s2", "s3", "s4", "always", "gated")})
    json.dump(out, open(os.path.join(O, "overhead_summary.json"), "w"), indent=1)
    if any(caps_out.values()):
        json.dump(caps_out, open(os.path.join(O, "overhead_caps_summary.json"), "w"), indent=1)
    # ---- print ---------------------------------------------------------------------
    ms = lambda x: f"{1000 * x:9.1f}"
    print(f"{out['n']} queries, {out['errors']} errors; differ from campaign: {out['differ_from_campaign']}")
    print(f"{'':16}{'median ms':>10}{'p95 ms':>10}{'p99 ms':>10}{'max ms':>10}{'total s':>10}")
    for k, v in out["per_stage"].items():
        print(f"{k:16}{ms(v['median'])}{ms(v['p95'])}{ms(v['p99'])}{ms(v['max'])}{v['total']:10.1f}")
    print("by status:", {s_: {k: round(1000 * v[k]['median'], 1) for k in v} for s_, v in out["by_status"].items()})
    print("by LIKE terms (median ms always/gated, n):", {b: (round(1000 * v['always']['median'], 1), round(1000 * v['gated']['median'], 1), v['always']['n']) for b, v in sorted(out["by_like_terms"].items())})
    print(f"original runtime: median {out['original_runtime']['median']:.3f} s, total {out['original_runtime']['total']:.0f} s; "
          f"overhead/original: {out['overhead_over_original']}")
    print("one-time column cost (s):", {c: round(v["total_s"], 2) for c, v in out["columns_once"].items()})
    for fam in [f for f in ("caps", "like_caps") if caps_out.get(f)]:
        print(f"\n{fam}:")
        for K, v in caps_out[fam].items():
            st_ = v["status"]
            print(f"  cap {K:>4}: changed {v['changed']:5}  complete {st_.get('complete', 0):5} partial {st_.get('partial', 0):5} "
                  f"unchanged {st_.get('impossible', 0):5}  widest {v['widest_like_terms']:>3} | always median {1000 * v['always']['median']:6.1f} ms "
                  f"p95 {1000 * v['always']['p95']:6.1f} total {v['always']['total']:5.0f} s | gated median {1000 * v['gated']['median']:6.1f} ms "
                  f"p95 {1000 * v['gated']['p95']:6.1f} total {v['gated']['total']:5.0f} s")

if __name__ == "__main__":
    main()
