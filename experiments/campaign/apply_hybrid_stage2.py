#!/usr/bin/env python3
"""Stage 2's HYBRID rule (adopted 2026-11-24) applied to the measured campaign, offline.

Rule (relic/reorder.py _choose_forced, sqlserver): a forced form (fence, CASE) is a candidate
only if its plan keeps the unforced plan's index access and parallelism; among the
candidates the one of least estimated cost (StatementSubTreeCost) is deployed; no candidate
-> the unforced form, except that a residual exposing the alternation defect is never left
unforced (then the cheaper forced form). The previous rule took the fence if it passed, else
CASE, else unforced.

No query is re-executed. Every partial rewrite whose prefilter splits from its residual had
all three forms timed -- in the campaign (force_* cells, plans force_*) and warm in the
re-measure session (fW_* cells, the same session as the deployed rewrite's rwW_*) -- and the
stored form statements equal the deployed statements (3,248 of 3,250). For a query whose
deployed form changes, the deployed rewrite's cells and plan are replaced by those of the
chosen form:
    results_final row    mechanism, rw_free_{s,cpu,dop,par,idx}, rw_rows, rw_free_npr
                         <- force_<form>_*
                         rw_dop1_*, rw_dop8_* <- run_hybrid_dop.py's re-timing of the chosen form at
                            MAXDOP 1 and 8 (results_hybrid_dop/); without it the campaign's cells of the old
                            form are kept and the row is flagged hybrid_dop_pending = true
    plans jsonl          plans["rw_free"] <- plans["force_<form>"]; plans["rw_dop1"/"rw_dop8"] <-
                            run_hybrid_dop.py's plans
    results_rwwarm row   mechanism, rwW_{s,cpu,dop,par,idx,npr,rows} <- fW_<form>_*
A query whose deployed statement already is the chosen form keeps its own cells.

  python3 experiments/campaign/apply_hybrid_stage2.py   ->  results_final_hybrid/, results_rwwarm_hybrid/, hybrid_choice.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, glob, re, html, shutil, collections
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(sys.maxsize)
from relic.reorder import _alternation_defect_exposed

RES, WARM = _loc(_OLD_HERE, "results_final"), _loc(_OLD_HERE, "results_rwwarm_final")
OUT_RES, OUT_WARM = _loc(_OLD_HERE, "results_final_hybrid"), _loc(_OLD_HERE, "results_rwwarm_hybrid")
M = ("naive", "case", "offset0")
MECH2FORM = {"plain": "naive", "case": "case", "offset0": "offset0"}
FORM2MECH = {v: k for k, v in MECH2FORM.items()}
RXC = re.compile(r'StatementSubTreeCost="([0-9.eE+-]+)"')
ST = re.compile(r'StatementText="([^"]*)"')
NPR = re.compile(r'NonParallelPlanReason="([^"]+)"')


def stmt(x):
    m = ST.search(x or ""); t = html.unescape(m.group(1)) if m else ""
    t = re.sub(r"^SELECT .*? FROM ", "FROM ", t, flags=re.S | re.I)
    t = re.sub(r"\b(where|from|and|or|select|order by|offset|rows)\b", lambda m: m.group(1).upper(), t, flags=re.I)
    return " ".join(t.split()).rstrip(";")


def feats(xml):
    ops = re.findall(r'PhysicalOp="([^"]+)"', xml)
    return dict(cost=float(RXC.search(xml).group(1)),
                par="Parallelism" in ops,
                idx=any(o in ("Index Seek", "Index Scan", "Clustered Index Seek", "Key Lookup") for o in ops))


def main():
    camp, warm, fields_c, fields_w = {}, {}, {}, {}
    for f in sorted(glob.glob(os.path.join(RES, "*.csv"))):
        ds = os.path.basename(f)[:-4]
        rd = csv.DictReader(open(f, encoding="utf-8")); fields_c[ds] = rd.fieldnames
        camp[ds] = list(rd)
        rw = csv.DictReader(open(os.path.join(WARM, f"{ds}.csv"), encoding="utf-8")); fields_w[ds] = rw.fieldnames
        warm[ds] = {r["qid"]: r for r in rw}
    plans = {}
    for f in sorted(glob.glob(os.path.join(RES, "plans", "*.jsonl"))):
        plans[f] = [json.loads(l) for l in open(f)]
    P = {d["qid"]: d["plans"] for lst in plans.values() for d in lst}

    choice, trans, kept_same_stmt = {}, collections.Counter(), 0
    for ds, rows in camp.items():
        for r in rows:
            q = r["qid"]; w = warm[ds][q]; p = P.get(q, {})
            if r["status"] != "partial" or not all(f"force_{m}" in p for m in M):
                continue
            if not all(w.get(f"fW_{m}_s") for m in M):
                continue
            if any(w.get(f"fW_{m}_rows") not in ("", None, r["orig_rows"]) for m in M):
                continue                        # a form returned other rows: leave untouched
            f = {m: feats(p[f"force_{m}"]) for m in M}
            ok = [m for m in ("offset0", "case")
                  if (f[m]["idx"] or not f["naive"]["idx"]) and (f[m]["par"] or not f["naive"]["par"])]
            if ok:
                new = min(ok, key=lambda m: (f[m]["cost"], ("offset0", "case").index(m)))
            elif _alternation_defect_exposed("REGEXP_LIKE(c, N'%s')" % r["inst_regex"].replace("'", "''")):
                new = min(("offset0", "case"), key=lambda m: f[m]["cost"])
            else:
                new = "naive"
            old = MECH2FORM[w.get("mechanism") or r["mechanism"]]
            same = stmt(p.get("rw_free")) == stmt(p[f"force_{new}"])
            choice[q] = dict(dataset=ds, old=FORM2MECH[old], new=FORM2MECH[new], substituted=not same,
                             cost={m: f[m]["cost"] for m in M})
            if old != new:
                trans[(FORM2MECH[old], FORM2MECH[new])] += 1
            if not same and old == new:
                print(f"  note: {q} keeps {FORM2MECH[new]} but its deployed statement differs from the stored form")
            kept_same_stmt += same and old != new

    sub = {q for q, c in choice.items() if c["substituted"]}
    newmech = {q: c["new"] for q, c in choice.items()}
    # MAXDOP 1 / 8 re-timing of the substituted forms (run_hybrid_dop.py), if present
    dop, dplans = {}, {}
    for d in (_loc(_OLD_HERE, "results_hybrid_dop"),):
        for f in glob.glob(os.path.join(d, "*.csv")):
            for r in csv.DictReader(open(f, encoding="utf-8")):
                assert r["qid"] in sub and not r["error"] and r["mechanism"] == newmech[r["qid"]], r["qid"]
                assert r["rw_dop1_rows"] == r["orig_rows"] == r["rw_dop8_rows"], r["qid"]
                dop[r["qid"]] = r
        for f in glob.glob(os.path.join(d, "plans", "*.jsonl")):
            for l in open(f):
                x = json.loads(l); dplans[x["qid"]] = x["plans"]
    assert not dop or set(dop) == sub == set(dplans), "MAXDOP re-timing does not cover the substituted queries"
    for d in (OUT_RES, OUT_WARM):
        if os.path.exists(d):
            shutil.rmtree(d)
    os.makedirs(os.path.join(OUT_RES, "plans")); os.makedirs(OUT_WARM)
    for ds, rows in camp.items():
        fc = fields_c[ds] + (["hybrid_dop_pending"] if "hybrid_dop_pending" not in fields_c[ds] else [])
        with open(os.path.join(OUT_RES, f"{ds}.csv"), "w", newline="", encoding="utf-8") as fh:
            wr = csv.DictWriter(fh, fieldnames=fc); wr.writeheader()
            for r in rows:
                r = dict(r); q = r["qid"]; r["hybrid_dop_pending"] = "false"
                if q in newmech:
                    r["mechanism"] = newmech[q]
                if q in sub:
                    m = MECH2FORM[newmech[q]]
                    for k in ("s", "cpu", "dop", "par", "idx"):
                        r[f"rw_free_{k}"] = r[f"force_{m}_{k}"]
                    r["rw_rows"] = r[f"force_{m}_rows"]
                    npr = NPR.search(P[q][f"force_{m}"]); r["rw_free_npr"] = npr.group(1) if npr else ""
                    if q in dop:
                        for dp in ("dop1", "dop8"):
                            for k in ("s", "cpu", "dop", "par", "idx", "npr"):
                                r[f"rw_{dp}_{k}"] = dop[q][f"rw_{dp}_{k}"]
                    else:
                        r["hybrid_dop_pending"] = "true"
                wr.writerow(r)
        with open(os.path.join(OUT_WARM, f"{ds}.csv"), "w", newline="", encoding="utf-8") as fh:
            wr = csv.DictWriter(fh, fieldnames=fields_w[ds]); wr.writeheader()
            for q, r in warm[ds].items():
                r = dict(r)
                if q in newmech:
                    r["mechanism"] = newmech[q]
                if q in sub:
                    m = MECH2FORM[newmech[q]]
                    for k in ("s", "cpu", "dop", "par", "idx", "npr", "rows"):
                        r[f"rwW_{k}"] = r[f"fW_{m}_{k}"]
                wr.writerow(r)
    for f, lst in plans.items():
        with open(os.path.join(OUT_RES, "plans", os.path.basename(f)), "w") as fh:
            for d in lst:
                if d["qid"] in sub:
                    d = dict(d); d["plans"] = dict(d["plans"])
                    d["plans"]["rw_free"] = d["plans"][f"force_{MECH2FORM[newmech[d['qid']]]}"]
                    if d["qid"] in dplans:
                        for dp in ("rw_dop1", "rw_dop8"):
                            d["plans"][dp] = dplans[d["qid"]][dp]
                fh.write(json.dumps(d) + "\n")
    json.dump(choice, open(_loc(_OLD_HERE, "hybrid_choice.json"), "w"), indent=0)
    json.dump(sorted(sub), open(_loc(_OLD_HERE, "hybrid_changed_qids.json"), "w"))
    print(f"partials scored {len(choice)}; deployed form changes {sum(trans.values())} {dict(trans)}")
    print(f"cells substituted for {len(sub)} queries; {kept_same_stmt} changed only in their recorded mechanism")
    print(f"MAXDOP 1/8 cells re-timed for {len(dop)} of them" + ("" if dop else " (none yet: flagged hybrid_dop_pending)"))
    print("mechanisms now:", dict(collections.Counter(c["new"] for c in choice.values())))


if __name__ == "__main__":
    main()
