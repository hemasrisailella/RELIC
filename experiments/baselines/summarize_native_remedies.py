#!/usr/bin/env python3
"""The native-remedies summary from the per-query files (native_baselines_dsb_tpcds.json,
700 queries of seven datasets despite its name, and native_baselines_bird_us_acc.json, 300).

Each arm's speedup is orig_s / arm_s with every time floored at 1 ms, as the campaign analyses do.
--hybrid: Stage 2's hybrid rule (build_hybrid.py) deploys CASE instead of the fence for some of
these queries; their rewrite arm is replaced by that form's warm time from data/campaign
(the re-measure session, a day before this experiment's session -- disclosed in the paper).

  python3 experiments/baselines/summarize_native_remedies.py [--hybrid]   ->  native_baselines_summary.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
import os, sys, json, csv, glob, argparse
import numpy as np
HERE = os.path.dirname(os.path.abspath(__file__))
csv.field_size_limit(sys.maxsize)
ARMS = ("rw_s", "hint_min_s", "hint_max_s", "orig_dop1_s", "orig_dop8_s", "ce_feedback_s")
FLOOR = 0.001


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--hybrid", action="store_true")
    a = ap.parse_args()
    R = (json.load(open(_loc(_OLD_HERE, "native_baselines_dsb_tpcds.json")))
         + json.load(open(_loc(_OLD_HERE, "native_baselines_bird_us_acc.json"))))
    sub = 0
    if a.hybrid:
        changed = set(json.load(open(_loc(_OLD_HERE, "hybrid_changed_qids.json"))))
        warm = {}
        for f in glob.glob(_loc(_OLD_HERE, "campaign_final", "*.csv")):
            for r in csv.DictReader(open(f, encoding="utf-8")):
                warm[r["qid"]] = r
        for r in R:
            if r["qid"] in changed:
                w = warm[r["qid"]]
                if w.get("rwW_rows") != str(r["orig_rows"]):
                    sys.exit(f"{r['qid']}: hybrid rewrite rows {w.get('rwW_rows')} != {r['orig_rows']}")
                r["rw_s"] = float(w["rwW_s"]); r["rw_rows"] = int(w["rwW_rows"]); sub += 1
    f = lambda x: max(float(x or 0), FLOOR)
    S = {"n": len(R)}
    for k in ARMS:
        sp = np.array([f(r["orig_s"]) / f(r[k]) for r in R])
        S[k] = dict(n=len(sp), geo=float(np.exp(np.log(sp).mean())), median=float(np.median(sp)),
                    slower=int((sp < 1).sum()))
    best3 = [f(r["orig_s"]) / min(f(r[k]) for k in ("hint_min_s", "hint_max_s", "ce_feedback_s")) for r in R]
    best5 = [f(r["orig_s"]) / min(f(r[k]) for k in ARMS[1:]) for r in R]
    S["best_remedy_geo"] = float(np.exp(np.mean(np.log(best5))))
    S["best_remedy_no_maxdop_geo"] = float(np.exp(np.mean(np.log(best3))))
    S["rw_beats_hint_min"] = int(sum(f(r["rw_s"]) < f(r["hint_min_s"]) for r in R))
    S["hybrid_substituted"] = sub
    json.dump(S, open(_loc(_OLD_HERE, "native_baselines_summary.json"), "w"), indent=1)
    print(json.dumps({k: (v if not isinstance(v, dict) else {kk: round(vv, 3) for kk, vv in v.items()})
                      for k, v in S.items()}, indent=1))


if __name__ == "__main__":
    main()
