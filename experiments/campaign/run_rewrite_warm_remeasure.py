#!/usr/bin/env python3
"""Warm re-measurement of every REWRITE-side cell the campaign timed at free DOP.

Why. run_campaign.py warms each query with ONE pass of the ORIGINAL, on the assumption that
the original loads every page the other cells need. It does not when the rewrite takes a
different access path (an index seek plus lookups the original's scan never touches), so
rw_free -- the rewrite's FIRST execution -- paid physical reads the original did not:
  original free vs MAXDOP 8 (warmed)      elapsed 1.003   cpu 1.007   (medians)
  index-using rewrite, free vs MAXDOP 8   elapsed 1.737   cpu 1.276
Elapsed inflates where CPU does not: I/O wait. The bias is against the rewrite. The forced
forms and the BLARE arms were likewise timed on their first execution.

What. For every campaign query, rebuild the deployed rewrite exactly as run_campaign.py did
(same Stage 1, Stage 2, assignment wrapper and scan hint), check it matches the campaign row
(status, mechanism, LIKE terms), then for the rewrite, each forced form of a partial, and the
BLARE arms of the sampled queries: one discarded warm-up execution, then one measured
execution at free DOP. Originals and the MAXDOP cells are unchanged and are not re-run.


  python3 experiments/campaign/run_rewrite_warm_remeasure.py --datasets dsb,tpcds        # resumable
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, time, argparse, re as _re
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(sys.maxsize)
import run_campaign as RC
import harness as M
from harness_statements import build_assign_any
from tsql_compat import nprefix
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
from relic.stage2_optimize import Stage2Optimizer
from relic.engines import make_engine
from relic.config import engine_creds
from blare_compare import blare_predicate
from relic.reorder import force_case_where, force_offset0_query

CELL = ("s", "cpu", "dop", "par", "idx", "npr", "rows")
FIELDS = (["qid", "dataset", "regime", "status", "mechanism", "like_terms", "matches_campaign",
           "orig_rows", "error"]
          + [f"rwW_{k}" for k in CELL]
          + [f"fW_{f}_{k}" for f in RC.FORCE_FORMS for k in CELL]
          + [f"bW_{t}_{k}" for t in ("blare3", "blareM") for k in CELL])


def warm_measure(cur, sql):
    """Discarded warm-up, then the campaign's own measure() at free DOP."""
    cur.execute("SET STATISTICS XML OFF"); cur.execute(sql)
    while cur.nextset():
        pass
    return RC.measure(cur, sql, None)


def put(rec, prefix, m):
    for k in CELL:
        rec[f"{prefix}_{k}"] = m.get(k)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets", required=True)
    ap.add_argument("--campaign", default=_loc(_OLD_HERE, "results_full"))
    ap.add_argument("--out", default=_loc(_OLD_HERE, "results_rwwarm"))
    ap.add_argument("--limit", type=int, default=0, help="queries per dataset (calibration)")
    ap.add_argument("--qids", default="", help="JSON list of qids: measure only these")
    ap.add_argument("--skip-qids", default="", help="JSON list of qids to leave out (re-measured elsewhere)")
    a = ap.parse_args()
    only = set(json.load(open(a.qids))) if a.qids else None
    skip = set(json.load(open(a.skip_qids))) if a.skip_qids else set()
    os.makedirs(a.out, exist_ok=True)
    for ds in a.datasets.split(","):
        camp = {r["qid"]: r for r in csv.DictReader(open(os.path.join(a.campaign, f"{ds}.csv"), encoding="utf-8"))}
        inst = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8"))}
        regime = "windex" if ds in RC.INDEXED else "woindex"
        path = os.path.join(a.out, f"{ds}.csv")
        done = set()
        if os.path.exists(path):
            done = {r["qid"] for r in csv.DictReader(open(path, encoding="utf-8"))}
        todo = [q for q in camp if q not in done and camp[q]["status"] in ("complete", "partial")
                and (only is None or q in only) and q not in skip]
        if a.limit:
            todo = todo[:a.limit]
        if not todo:
            print(f"{ds}: nothing to do"); continue
        con, cur = M.connect(inst[todo[0]]["db"])
        for knob in ("CE_FEEDBACK", "DOP_FEEDBACK", "MEMORY_GRANT_FEEDBACK_PERSISTENCE"):
            try: cur.execute(f"ALTER DATABASE SCOPED CONFIGURATION SET {knob} = OFF")
            except Exception: pass
        if regime == "windex":
            M.ensure_indexes(cur, ds, RC._L())
        _e, _c = engine_creds("sqlserver")
        eng = make_engine("sqlserver", _c); ec = eng.connect(inst[todo[0]]["db"])
        s1 = Stage1Converter(min_len=1, engine="sqlserver")
        ntok = _rt.set_column_newline(True); etok = _rt._ENGINE.set("sqlserver")
        force, types, t0, n = (regime == "woindex"), {}, time.time(), 0
        fh = open(path, "a", newline="", encoding="utf-8")
        w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
        if not done:
            w.writeheader(); fh.flush()
        print(f"\n=== {ds} [{regime}] {len(todo)} queries ===", flush=True)
        try:
            for q in todo:
                cr, r = camp[q], inst[q]
                tbl, col, pat = cr["table"], cr["column"], cr["inst_regex"]
                if (tbl, col) not in types:
                    types[(tbl, col)] = M.get_coltypes(cur, tbl)
                oq = f"select * from {tbl} where regexp_like({col},N'{pat.replace(chr(39), chr(39) * 2)}')"
                rec = dict(qid=q, dataset=ds, regime=regime, orig_rows=cr["orig_rows"])
                try:
                    c = s1.convert(oq)
                    _rt._ENGINE.set("sqlserver")
                    o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
                    _rt._ENGINE.set("sqlserver")
                    lt = len(_re.findall(r"\bLIKE\b", o.optimized_query, _re.I))
                    rec.update(status=c.status, mechanism=o.mechanism, like_terms=lt)
                    rec["matches_campaign"] = str(c.status == cr["status"] and o.mechanism == cr["mechanism"]
                                                  and str(lt) == cr["like_terms"]).lower()
                    sr = nprefix(build_assign_any(o.optimized_query, tbl, types[(tbl, col)], force))
                    put(rec, "rwW", warm_measure(cur, sr))
                    if c.status == "partial" and cr["force_measured"] == "true":
                        body = (c.naive_query or "").split(" where ", 1)[-1]
                        mm = _re.search(r"\bAND\s+REGEXP_LIKE\b", body, _re.I)
                        pf, rx = body[:mm.start()].strip(), body[mm.start() + 4:].strip()
                        forms = {"naive": f"select * from {tbl} where {pf} AND {rx}",
                                 "case": f"select * from {tbl} where {force_case_where(pf, rx, engine='sqlserver')}",
                                 "offset0": force_offset0_query(tbl, pf, rx, "*", "sqlserver")}
                        for fn, fq in forms.items():
                            put(rec, f"fW_{fn}", warm_measure(cur, nprefix(build_assign_any(fq, tbl, types[(tbl, col)], force))))
                    if cr.get("blare_sampled") == "true":
                        for tag, mode in (("blare3", "3way"), ("blareM", "multi")):
                            bp = blare_predicate(pat, col, mode)
                            bq = oq if bp is None else f"select * from {tbl} where {bp}"
                            put(rec, f"bW_{tag}", warm_measure(cur, nprefix(build_assign_any(bq, tbl, types[(tbl, col)], force))))
                except Exception as e:
                    rec["error"] = str(e).split("SQL Server]")[-1][:90]
                w.writerow(rec); fh.flush(); n += 1
                old = cr.get("rw_free_s") or "-"
                print(f"  [{n}/{len(todo)}] {q:14} {rec.get('status','?'):8} rw warm {rec.get('rwW_s','-')}s "
                      f"(campaign {old}s) match={rec.get('matches_campaign')}  ({time.time()-t0:.0f}s)", flush=True)
        finally:
            fh.close(); _rt._COL_NEWLINE.reset(ntok); _rt._ENGINE.reset(etok); con.close()
        print(f"{ds}: {n} queries in {(time.time()-t0)/60:.1f} min", flush=True)


if __name__ == "__main__":
    main()
