#!/usr/bin/env python3
"""The campaign as the papers report it: one table per dataset in data/campaign/.

The campaign is produced in stages (run_campaign.py, then run_rewrite_warm_remeasure.py, run_extension_remeasure.py
with merge_extension_remeasure.py, run_hybrid_maxdop_retime.py with apply_hybrid_stage2.py), which write under
runs/campaign/. Its last stage leaves two tables per dataset with the same queries: the campaign table (the original
at free DOP and MAXDOP 1 / 8, the rewrite at MAXDOP 1 / 8, the forced forms, BLARE's sample) and the warm
re-measurement (the deployed rewrite at free DOP after its own warm-up, rwW_*, the three forms, fW_*, and BLARE's arms,
bW_*). This script joins them on qid into data/campaign/<dataset>.csv -- the campaign's columns, then the warm
re-measurement's own -- after checking that the two agree on the queries and on every column they share; and copies the
plans to data/campaign/plans/. Every analysis reads that table (RELIC_RESULTS / RELIC_WARM select another).

  python3 experiments/campaign/merge_final_campaign.py [--final runs/campaign/6_final]
          [--warm runs/campaign/6_final_rewrite_warm] [--out data/campaign]
"""
import os, sys, csv, glob, shutil, argparse

csv.field_size_limit(sys.maxsize)
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def merge(final_dir, warm_dir, out_dir, plans=True):
    """Join final_dir/<ds>.csv and warm_dir/<ds>.csv on qid into out_dir/<ds>.csv; returns {dataset: rows}."""
    os.makedirs(out_dir, exist_ok=True)
    done = {}
    for f in sorted(glob.glob(os.path.join(final_dir, "*.csv"))):
        ds = os.path.basename(f)[:-4]
        with open(f, encoding="utf-8", newline="") as fh:
            rd = csv.DictReader(fh); cols = list(rd.fieldnames); rows = list(rd)
        with open(os.path.join(warm_dir, f"{ds}.csv"), encoding="utf-8", newline="") as fh:
            rw = csv.DictReader(fh); wcols = list(rw.fieldnames); warm = {r["qid"]: r for r in rw}
        assert {r["qid"] for r in rows} == set(warm), f"{ds}: the two tables hold different queries"
        shared = [c for c in wcols if c in cols]
        bad = [(r["qid"], c) for r in rows for c in shared if r[c] != warm[r["qid"]][c]]
        assert not bad, f"{ds}: the tables disagree on {len(bad)} shared cells, e.g. {bad[:3]}"
        own = [c for c in wcols if c not in cols]
        with open(os.path.join(out_dir, f"{ds}.csv"), "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=cols + own); w.writeheader()
            for r in rows:
                w.writerow({**r, **{c: warm[r["qid"]][c] for c in own}})
        done[ds] = len(rows)
    if plans and os.path.isdir(os.path.join(final_dir, "plans")):
        shutil.copytree(os.path.join(final_dir, "plans"), os.path.join(out_dir, "plans"), dirs_exist_ok=True)
    return done


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--final", default=os.path.join(ROOT, "runs", "campaign", "6_final"))
    ap.add_argument("--warm", default=os.path.join(ROOT, "runs", "campaign", "6_final_rewrite_warm"))
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "campaign"))
    a = ap.parse_args()
    n = merge(a.final, a.warm, a.out)
    print(f"{sum(n.values()):,} queries of {len(n)} datasets -> {a.out}")


if __name__ == "__main__":
    main()
