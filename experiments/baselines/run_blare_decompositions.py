#!/usr/bin/env python3
"""BLARE's two static decompositions on EVERY campaign query, not just the every-fifth sample.

The campaign measured BLARE's 3-way and multi-way splits, as SQL prefilters conjoined with the
original REGEXP_LIKE, on every fifth query (blare_sampled, 2,000 queries); run_rw_warm.py
re-timed those warm (results_rwwarm_final, bW_*). This script times the other 8,000 with the
same code path, so the merged file covers all 10,000:

  * predicates   data/baselines/blare_compare/run_blare_compare.blare_predicate(pattern, column, mode), unchanged;
                 no literal -> BLARE's 'direct' mode, i.e. the original query
  * statement    the campaign's assignment wrapper and scan hint (build_assign_any, nprefix,
                 WITH (INDEX(0)) on the no-index datasets), as in run_rw_warm.py
  * protocol     one discarded warm-up execution, then run_campaign.measure() at free DOP;
                 CE/DOP/memory-grant feedback off, as in run_rw_warm.py

One difference, by design: when the 3-way and multi-way statements are IDENTICAL (true for
two thirds of the sample, mostly patterns with no top-level literal), the statement is timed
once and the measurement recorded for both arms (same_sql = true). Timing the same SQL twice
only adds a second noisy sample of it.

--recheck N re-times the first N already-sampled queries of each dataset (recheck = true) so
the new session can be compared with the earlier bW_* values: a cross-session drift check.

  python3 -u experiments/baselines/run_blare_decompositions.py --datasets dsb,tpcds --recheck 20      # resumable
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, time, argparse
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(sys.maxsize)
import run_campaign as RC
import harness as M
from harness_statements import build_assign_any
from tsql_compat import nprefix
from relic import translate as _rt
from blare_compare import blare_predicate

# blare_predicate escapes literals with the translator's _like_lit/_sql_str, which follow the
# translator's ENGINE context (default postgres): without this, a newline literal is written
# E'...' (a T-SQL syntax error) and a literal '[' is left unescaped (a bracket in T-SQL LIKE).
# run_rw_warm.py set the same context for the sampled 2,000; set it once for the whole run.
_rt.set_column_newline(True)
_rt._ENGINE.set("sqlserver")

CELL = ("s", "cpu", "dop", "par", "idx", "npr", "rows")
FIELDS = (["qid", "dataset", "regime", "sampled", "recheck", "same_sql", "orig_rows",
           "blare3_pred", "blareM_pred", "error"]
          + [f"bW_{t}_{k}" for t in ("blare3", "blareM") for k in CELL])


def warm_measure(cur, sql):
    """Discarded warm-up, then the campaign's own measure() at free DOP (run_rw_warm.py)."""
    cur.execute("SET STATISTICS XML OFF"); cur.execute(sql)
    while cur.nextset():
        pass
    return RC.measure(cur, sql, None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets", required=True)
    ap.add_argument("--campaign", default=_loc(_OLD_HERE, "campaign_final"))
    ap.add_argument("--out", default=_loc(_OLD_HERE, "results_blare_all"))
    ap.add_argument("--recheck", type=int, default=0,
                    help="also re-time the first N already-sampled queries per dataset")
    ap.add_argument("--limit", type=int, default=0, help="new queries per dataset (smoke test)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    for ds in a.datasets.split(","):
        camp = {r["qid"]: r for r in csv.DictReader(open(os.path.join(a.campaign, f"{ds}.csv"), encoding="utf-8"))}
        inst = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8"))}
        regime = "windex" if ds in RC.INDEXED else "woindex"
        path = os.path.join(a.out, f"{ds}.csv")
        done = set()
        if os.path.exists(path):
            done = {r["qid"] for r in csv.DictReader(open(path, encoding="utf-8"))}
        sampled = [q for q in camp if camp[q].get("blare_sampled") == "true"]
        recheck = [q for q in sampled[:a.recheck] if q not in done]
        new = [q for q in camp if camp[q].get("blare_sampled") != "true" and q not in done]
        if a.limit:
            new = new[:a.limit]
        todo = recheck + new                    # drift check first, close to the old session
        if not todo:
            print(f"{ds}: nothing to do"); continue
        con, cur = M.connect(inst[todo[0]]["db"])
        for knob in ("CE_FEEDBACK", "DOP_FEEDBACK", "MEMORY_GRANT_FEEDBACK_PERSISTENCE"):
            try: cur.execute(f"ALTER DATABASE SCOPED CONFIGURATION SET {knob} = OFF")
            except Exception: pass
        if regime == "windex":
            M.ensure_indexes(cur, ds, RC._L())
        force, types, t0, n = (regime == "woindex"), {}, time.time(), 0
        fh = open(path, "a", newline="", encoding="utf-8")
        w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
        if not done:
            w.writeheader(); fh.flush()
        print(f"\n=== {ds} [{regime}] {len(recheck)} recheck + {len(new)} new ===", flush=True)
        try:
            for q in todo:
                cr = camp[q]
                tbl, col, pat = cr["table"], cr["column"], cr["inst_regex"]
                if (tbl, col) not in types:
                    types[(tbl, col)] = M.get_coltypes(cur, tbl)
                oq = f"select * from {tbl} where regexp_like({col},N'{pat.replace(chr(39), chr(39) * 2)}')"
                rec = dict(qid=q, dataset=ds, regime=regime, orig_rows=cr["orig_rows"],
                           sampled=str(cr.get("blare_sampled") == "true").lower(),
                           recheck=str(q in recheck).lower())
                try:
                    sql = {}
                    assert _rt._ENGINE.get() == "sqlserver", "translator engine context lost"
                    for tag, mode in (("blare3", "3way"), ("blareM", "multi")):
                        bp = blare_predicate(pat, col, mode)
                        rec[f"{tag}_pred"] = bp or ""
                        bq = oq if bp is None else f"select * from {tbl} where {bp}"
                        sql[tag] = nprefix(build_assign_any(bq, tbl, types[(tbl, col)], force))
                    rec["same_sql"] = str(sql["blare3"] == sql["blareM"]).lower()
                    m3 = warm_measure(cur, sql["blare3"])
                    mm = m3 if sql["blare3"] == sql["blareM"] else warm_measure(cur, sql["blareM"])
                    for tag, m in (("blare3", m3), ("blareM", mm)):
                        for k in CELL:
                            rec[f"bW_{tag}_{k}"] = m.get(k)
                except Exception as e:
                    rec["error"] = str(e).split("SQL Server]")[-1][:90]
                w.writerow(rec); fh.flush(); n += 1
                agree = (str(rec.get("bW_blare3_rows")) == cr["orig_rows"]
                         and str(rec.get("bW_blareM_rows")) == cr["orig_rows"])
                print(f"  [{n}/{len(todo)}] {q:14} 3way {rec.get('bW_blare3_s', '-')}s "
                      f"multi {rec.get('bW_blareM_s', '-')}s same={rec.get('same_sql')} "
                      f"rows_ok={agree}{' RECHECK' if q in recheck else ''}"
                      f"{' ERR ' + rec['error'] if rec.get('error') else ''}  ({time.time() - t0:.0f}s)",
                      flush=True)
        finally:
            fh.close(); con.close()
        print(f"{ds}: {n} queries in {(time.time() - t0) / 60:.1f} min", flush=True)


if __name__ == "__main__":
    main()
