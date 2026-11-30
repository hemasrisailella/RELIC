#!/usr/bin/env python3
"""Re-measure the queries whose rewrite the converter extensions of 2026-11-18 changed.

The extensions (RE2's \\d \\w \\s as classes, one-character negated classes, counted repeats
up to 64, a leading (?i), classes as positioned prefilter members) change the emitted
rewrite of 589 of the 10,000 campaign queries (changed_qids_ext.json). For those queries
only the REWRITE-side cells are stale. The others are not re-run:
  * the original's cells (orig_*): the original query is untouched by the converter. The
    warm re-measure already pairs these campaign originals with rewrites timed in a later
    session, and run_protocol_checks.py bounds that drift;
  * the BLARE arms: BLARE's split depends on the regex only. Their warm cells are kept from
    results_rwwarm and measured here only where that file has none.

Per query, under the warm protocol (one discarded warm-up, then measured executions):
  rewrite at free DOP, MAXDOP 1 and MAXDOP 8, and each forced form of a partial
  (naive / CASE / OFFSET 0), with plans stored.
Writes drop-in rows in both formats -- results_full_ext/{ds}.csv (campaign columns, orig_*
and blare_* copied from the campaign row) and results_rwwarm_ext/{ds}.csv (warm columns) --
so the analysis replaces those qids' rows. Resumable.

  python3 experiments/campaign/run_extension_remeasure.py --datasets dsb,tpch --qids changed_qids_ext.json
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
import run_rewrite_warm_remeasure as RW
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


def warmup(cur, sql):
    cur.execute("SET STATISTICS XML OFF"); cur.execute(sql)
    while cur.nextset():
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets", required=True)
    ap.add_argument("--qids", required=True)
    ap.add_argument("--campaign", default=_loc(_OLD_HERE, "results_full"))
    ap.add_argument("--warm", default=_loc(_OLD_HERE, "results_rwwarm"))
    ap.add_argument("--out-campaign", default=_loc(_OLD_HERE, "results_full_ext"))
    ap.add_argument("--out-warm", default=_loc(_OLD_HERE, "results_rwwarm_ext"))
    a = ap.parse_args()
    only = set(json.load(open(a.qids)))
    os.makedirs(os.path.join(a.out_campaign, "plans"), exist_ok=True); os.makedirs(a.out_warm, exist_ok=True)
    for ds in a.datasets.split(","):
        camp = {r["qid"]: r for r in csv.DictReader(open(os.path.join(a.campaign, f"{ds}.csv"), encoding="utf-8"))}
        wp = os.path.join(a.warm, f"{ds}.csv")
        oldw = ({r["qid"]: r for r in csv.DictReader(open(wp, encoding="utf-8"))} if os.path.exists(wp) else {})
        inst = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8"))}
        regime = "windex" if ds in RC.INDEXED else "woindex"
        cpath, wpath = os.path.join(a.out_campaign, f"{ds}.csv"), os.path.join(a.out_warm, f"{ds}.csv")
        done = ({r["qid"] for r in csv.DictReader(open(cpath, encoding="utf-8"))} if os.path.exists(cpath) else set())
        todo = [q for q in camp if q in only and q not in done and camp[q]["status"] in ("complete", "partial")]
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
        cfh = open(cpath, "a", newline="", encoding="utf-8"); wfh = open(wpath, "a", newline="", encoding="utf-8")
        cw = csv.DictWriter(cfh, fieldnames=RC.FIELDS, extrasaction="ignore")
        ww = csv.DictWriter(wfh, fieldnames=RW.FIELDS, extrasaction="ignore")
        if not done:
            cw.writeheader(); ww.writeheader(); cfh.flush(); wfh.flush()
        pfh = open(os.path.join(a.out_campaign, "plans", f"{ds}_{regime}.jsonl"), "a", encoding="utf-8")
        print(f"\n=== {ds} [{regime}] {len(todo)} changed queries ===", flush=True)
        try:
            for q in todo:
                cr, r = camp[q], inst[q]
                tbl, col, pat = cr["table"], cr["column"], cr["inst_regex"]
                if (tbl, col) not in types:
                    types[(tbl, col)] = M.get_coltypes(cur, tbl)
                oq = f"select * from {tbl} where regexp_like({col},N'{pat.replace(chr(39), chr(39) * 2)}')"
                # campaign row: everything not rewrite-side is the campaign's own
                rec = {k: cr.get(k, "") for k in RC.FIELDS}
                for k in list(rec):
                    if k.startswith(("rw_", "force_")) or k in ("rows_agree", "error"):
                        rec[k] = ""
                wrec = dict(qid=q, dataset=ds, regime=regime, orig_rows=cr["orig_rows"], matches_campaign="ext")
                ow = oldw.get(q, {})
                for k in RW.FIELDS:
                    if k.startswith("bW_") and ow.get(k):
                        wrec[k] = ow[k]
                plans = {}
                try:
                    c = s1.convert(oq); _rt._ENGINE.set("sqlserver")
                    if not c.translatable:
                        rec["status"] = "impossible"; cw.writerow(rec); cfh.flush(); continue
                    o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
                    _rt._ENGINE.set("sqlserver")
                    lt = len(_re.findall(r"\bLIKE\b", o.optimized_query, _re.I))
                    rec.update(status=c.status, mechanism=o.mechanism, like_terms=lt)
                    wrec.update(status=c.status, mechanism=o.mechanism, like_terms=lt)
                    sr = nprefix(build_assign_any(o.optimized_query, tbl, types[(tbl, col)], force))
                    warmup(cur, sr)
                    for dname, dval in RC.DOPS:
                        m = RC.measure(cur, sr, dval)
                        for k in ("s", "cpu", "dop", "par", "idx", "npr"):
                            rec[f"rw_{dname}_{k}"] = m[k]
                        plans[f"rw_{dname}"] = m["xml"]
                        if dname == "free":
                            rec["rw_rows"] = m["rows"]
                            RW.put(wrec, "rwW", m)
                    rec["rows_agree"] = str(str(rec.get("rw_rows")) == str(cr["orig_rows"])).lower()
                    rec["force_measured"] = str(c.status == "partial").lower()
                    if c.status == "partial":
                        body = (c.naive_query or "").split(" where ", 1)[-1]
                        mm = _re.search(r"\bAND\s+REGEXP_LIKE\b", body, _re.I)
                        if mm and len(_re.findall(r"REGEXP_LIKE", body, _re.I)) > 1:
                            mm = None; rec["force_measured"] = "branch-split"
                        if mm and body[:mm.start()].count("(") != body[:mm.start()].count(")"):
                            mm = None; rec["force_measured"] = "unsplittable"
                        if mm:
                            pf, rx = body[:mm.start()].strip(), body[mm.start() + 4:].strip()
                            forms = {"naive": f"select * from {tbl} where {pf} AND {rx}",
                                     "case": f"select * from {tbl} where {force_case_where(pf, rx, engine='sqlserver')}",
                                     "offset0": force_offset0_query(tbl, pf, rx, "*", "sqlserver")}
                            for fn, fq in forms.items():
                                fs = nprefix(build_assign_any(fq, tbl, types[(tbl, col)], force))
                                warmup(cur, fs)
                                mf = RC.measure(cur, fs, None)
                                for k in ("s", "cpu", "dop", "par", "idx"):
                                    rec[f"force_{fn}_{k}"] = mf[k]
                                rec[f"force_{fn}_rows"] = mf["rows"]
                                plans[f"force_{fn}"] = mf["xml"]
                                RW.put(wrec, f"fW_{fn}", mf)
                            rec["force_rows_agree"] = str(len({str(rec.get(f"force_{f}_rows")) for f in RC.FORCE_FORMS}) == 1).lower()
                    if cr.get("blare_sampled") == "true" and not wrec.get("bW_blare3_s"):
                        for tag, mode in (("blare3", "3way"), ("blareM", "multi")):
                            bp = blare_predicate(pat, col, mode)
                            bq = oq if bp is None else f"select * from {tbl} where {bp}"
                            wrec.update({k: v for k, v in [(f"bW_{tag}_{kk}", vv) for kk, vv in
                                         RW.warm_measure(cur, nprefix(build_assign_any(bq, tbl, types[(tbl, col)], force))).items()
                                         if kk in RW.CELL]})
                except Exception as e:
                    rec["error"] = wrec["error"] = str(e).split("SQL Server]")[-1][:90]
                cw.writerow(rec); ww.writerow(wrec); cfh.flush(); wfh.flush()
                if plans:
                    pfh.write(json.dumps({"qid": q, "dataset": ds, "regime": regime, "plans": plans}) + "\n"); pfh.flush()
                n += 1
                print(f"  [{n}/{len(todo)}] {q:14} {rec.get('status','?'):8} rw {rec.get('rw_free_s','-')}s "
                      f"(was {cr.get('rw_free_s') or '-'}s, orig {cr.get('orig_free_s')}s) rows_agree={rec.get('rows_agree')} "
                      f"({time.time()-t0:.0f}s)", flush=True)
        finally:
            cfh.close(); wfh.close(); pfh.close()
            _rt._COL_NEWLINE.reset(ntok); _rt._ENGINE.reset(etok); con.close()
        print(f"{ds}: {n} queries in {(time.time()-t0)/60:.1f} min", flush=True)


if __name__ == "__main__":
    main()
