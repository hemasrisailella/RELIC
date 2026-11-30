#!/usr/bin/env python3
"""Merge the changed-query re-measurement into the campaign, without touching the originals.

The converter's final extensions changed the rewrite of 1,979 queries (changed_qids_ext.json),
whose rewrite-side cells run_ext_remeasure.py re-measured. This writes

  results_final/{ds}.csv          results_full rows, the changed qids replaced by
                                  results_full_ext rows (which carry the campaign's orig_* and
                                  blare_* cells and the new rw_* and force_* cells)
  results_final/plans/*.jsonl     the campaign's plans, with each changed qid's rewrite-side
                                  plans (rw_*, force_*) replaced and its orig_* plans kept
  results_rwwarm_final/{ds}.csv   results_rwwarm rows minus the changed qids, plus the
                                  results_rwwarm_ext rows

and checks: every campaign query rewritten under the final converter has exactly one row in
each file, the changed rows agree with the original's row count, and the status split is the
final converter's. Point the analyses at the output with
  RELIC_RESULTS=runs/campaign/4_merged RELIC_WARM=runs/campaign/4_merged_rewrite_warm

  python3 experiments/campaign/merge_extension_remeasure.py [--allow-missing]
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
import os, sys, csv, json, argparse, collections
HERE = os.path.dirname(os.path.abspath(__file__))
csv.field_size_limit(sys.maxsize)
DATASETS = ["bird", "dblp", "dsb", "enron", "imdb", "prosite", "tpcds", "tpch", "us_acc", "webpages"]


def read(path):
    with open(path, encoding="utf-8") as fh:
        r = csv.DictReader(fh)
        return r.fieldnames, list(r)


def write(path, fields, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader(); w.writerows(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-missing", action="store_true",
                    help="write the merge even if some changed qids have no re-measured row yet")
    a = ap.parse_args()
    changed = set(json.load(open(_loc(_OLD_HERE, "changed_qids_ext.json"))))
    out_c, out_w = _loc(_OLD_HERE, "results_final"), _loc(_OLD_HERE, "results_rwwarm_final")
    os.makedirs(os.path.join(out_c, "plans"), exist_ok=True); os.makedirs(out_w, exist_ok=True)
    tot = collections.Counter(); problems = []
    for ds in DATASETS:
        cf, camp = read(_loc(_OLD_HERE, "results_full", f"{ds}.csv"))
        _, ext = read(_loc(_OLD_HERE, "results_full_ext", f"{ds}.csv"))
        wf, warm = read(_loc(_OLD_HERE, "results_rwwarm", f"{ds}.csv"))
        _, wext = read(_loc(_OLD_HERE, "results_rwwarm_ext", f"{ds}.csv"))
        ext_by, wext_by = {r["qid"]: r for r in ext}, {r["qid"]: r for r in wext}
        ch_ds = {r["qid"] for r in camp if r["qid"] in changed}
        missing = sorted(ch_ds - set(ext_by))
        if missing:
            problems.append(f"{ds}: {len(missing)} changed qids not re-measured yet, e.g. {missing[:3]}")
        merged = [ext_by.get(r["qid"], r) if r["qid"] in changed else r for r in camp]
        # Stage 2 picks the deployed form by compiling the three forms (SHOWPLAN only) and taking
        # the first forced one that keeps the plain plan's index and parallelism. Near a plan
        # threshold that check can come out differently in another session; the deployed
        # rewrite's timing (rwW) is from the warm session, so record the warm session's choice
        # where the rewrite text is the same and only the mechanism differs.
        wby = {r["qid"]: r for r in warm}
        flips = []
        for i, r in enumerate(merged):
            w = wby.get(r["qid"])
            if (r["qid"] not in changed and w and w.get("matches_campaign") == "false"
                    and w["status"] == r["status"] and w["like_terms"] == r["like_terms"]
                    and w["mechanism"] != r["mechanism"]):
                merged[i] = dict(r, mechanism=w["mechanism"]); flips.append((r["qid"], r["mechanism"], w["mechanism"]))
        if flips:
            print(f"  {ds}: Stage 2 mechanism taken from the warm session for {flips}")
            tot["mechanism_from_warm"] += len(flips)
        write(os.path.join(out_c, f"{ds}.csv"), cf, merged)
        # warm rows: drop every changed qid's old row, add the re-measured one
        wm = [r for r in warm if r["qid"] not in changed] + [wext_by[q] for q in sorted(ch_ds) if q in wext_by]
        write(os.path.join(out_w, f"{ds}.csv"), wf, wm)
        # coverage: one warm row per rewritten campaign query
        rewritten = {r["qid"] for r in merged if r["status"] in ("complete", "partial")}
        wq = collections.Counter(r["qid"] for r in wm)
        dup = [q for q, n in wq.items() if n > 1]
        nowarm = sorted(rewritten - set(wq))
        if dup:
            problems.append(f"{ds}: {len(dup)} duplicate warm rows, e.g. {dup[:3]}")
        if nowarm:
            problems.append(f"{ds}: {len(nowarm)} rewritten queries without a warm row, e.g. {nowarm[:3]}")
        bad_rows = [r["qid"] for r in merged if r["qid"] in changed and r["qid"] in ext_by
                    and r.get("rows_agree") != "true"]
        if bad_rows:
            problems.append(f"{ds}: {len(bad_rows)} re-measured rewrites disagree on rows, e.g. {bad_rows[:3]}")
        errs = [r["qid"] for r in merged if r["qid"] in changed and r["qid"] in ext_by and r.get("error")]
        if errs:
            problems.append(f"{ds}: {len(errs)} re-measured rows carry an error, e.g. {errs[:3]}")
        # plans: keep orig_* of the campaign record, take rw_* / force_* from the re-measure
        regime = merged[0]["regime"]
        pc = _loc(_OLD_HERE, "results_full", "plans", f"{ds}_{regime}.jsonl")
        pe = _loc(_OLD_HERE, "results_full_ext", "plans", f"{ds}_{regime}.jsonl")
        ep = {}
        if os.path.exists(pe):
            for line in open(pe, encoding="utf-8"):
                d = json.loads(line); ep[d["qid"]] = d
        with open(os.path.join(out_c, "plans", f"{ds}_{regime}.jsonl"), "w", encoding="utf-8") as fh:
            for line in open(pc, encoding="utf-8"):
                d = json.loads(line)
                if d["qid"] in ep:
                    keep = {k: v for k, v in d["plans"].items() if k.startswith("orig_")}
                    keep.update(ep[d["qid"]]["plans"]); d["plans"] = keep
                fh.write(json.dumps(d) + "\n")
        st = collections.Counter(r["status"] for r in merged)
        tot.update(st); tot["replaced"] += sum(1 for r in camp if r["qid"] in ext_by and r["qid"] in changed)
        print(f"{ds:9} replaced {sum(1 for q in ch_ds if q in ext_by):4}/{len(ch_ds):3}  "
              f"warm rows {len(wm):5}  status {dict(st)}")
    print(f"\nreplaced {tot['replaced']} of {len(changed)} changed queries; "
          f"complete {tot['complete']}, partial {tot['partial']}")
    if tot["complete"] != 6720 or tot["partial"] != 3280:
        problems.append(f"status split {tot['complete']}/{tot['partial']} is not the final converter's 6,720/3,280")
    if problems:
        print("\nPROBLEMS:"); [print("  " + p) for p in problems]
        if not a.allow_missing:
            sys.exit(1)
    else:
        print("all checks passed")


if __name__ == "__main__":
    main()
