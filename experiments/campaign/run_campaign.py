#!/usr/bin/env python3
"""The RELIC re-measurement campaign: CU10, bracket+dot converter, narrowed schemas.

Design (locked with the authors):
  * 7 datasets have at least one indexable column -> run WITH INDEX, on indexed columns only
  * 3 datasets have none at all                  -> run NO INDEX, reported as unindexable
  * cells: warm cache x {free DOP, MAXDOP 1, MAXDOP 8} x {original, rewrite}
  * CPU time recorded next to elapsed for every cell

Warm-up: ONE per query, using the ORIGINAL at free DOP, which scans the whole table and so
loads every page the other cells need. The buffer pool is independent of DOP, so the six
measured cells all run warm off that single pass -- 7 executions per query rather than 12.
Compile time is excluded because ElapsedTime from QueryTimeStats is execution time only.

Pattern order is RANDOMISED under a fixed seed and rows are written incrementally, so the
results at ANY cut-off are an unbiased sample rather than a prefix of the library. (A
prefix is badly skewed: the first 150 patterns are 78% one family.)

Resumable: re-running skips qids already present in the output file.

  python3 experiments/campaign/run_campaign.py --datasets tpch --limit 20      # calibration slice
  python3 experiments/campaign/run_campaign.py                                  # everything
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, time, json, random, argparse, re as _re
HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from harness_statements import build_assign_any
from tsql_compat import nprefix, unsupported_reason
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
from relic.stage2_optimize import Stage2Optimizer
from relic.engines import make_engine
from relic.config import engine_creds
from blare_compare import blare_predicate       # BLARE's split as a SQL prefilter
from relic.reorder import force_case_where, force_offset0_query

# columns that carry an index -- the with-index group
INDEXED = {
    "dblp":   ["title"],
    "dsb":    ["i_item_desc"],
    "enron":  ["subject"],
    "imdb":   ["primaryname", "primarytitle"],
    "tpcds":  ["c_email_address", "c_last_name", "i_item_desc", "i_product_name"],
    "tpch":   ["c_phone", "l_comment", "o_comment", "p_name"],
    "us_acc": ["description"],
}
# no indexable column exists on these at all (all NVARCHAR(MAX) over the 850-char key limit)
NOINDEX = {"bird": ["content"], "prosite": ["sequence"], "webpages": ["content"]}
DOPS = [("free", None), ("dop1", 1), ("dop8", 8)]

BLARE_DOPS = [("free", None), ("dop1", 1)]
FORCE_FORMS = ("naive", "case", "offset0")      # Section 6.3's comparison
FIELDS = (["qid", "pattern_id", "dataset", "regime", "table", "column", "status", "mechanism",
           "like_terms", "inst_regex", "orig_rows", "rw_rows", "rows_agree", "error"]
          + [f"{f}_{d}_{m}" for f in ("orig", "rw") for d, _ in DOPS
             for m in ("s", "cpu", "dop", "par", "idx", "npr")]
          + ["force_measured", "force_rows_agree"]
          + [f"force_{f}_{m}" for f in FORCE_FORMS for m in ("s", "cpu", "dop", "par", "idx", "rows")]
          + ["blare_sampled", "blare3_mode", "blare3_rows", "blareM_rows", "blare_rows_agree"]
          + [f"{f}_{d}_{m}" for f in ("blare3", "blareM") for d, _ in BLARE_DOPS
             for m in ("s", "cpu", "dop", "idx")])


LAST_SQL = {"sql": None, "dop": None}


def measure(cur, sql, maxdop):
    """One warm measured execution. Returns elapsed, cpu, dop, parallel, index-used, rows."""
    # build_assign_any terminates the batch with ';', so OPTION must go INSIDE the
    # statement -- appended after the semicolon it is "Incorrect syntax near OPTION".
    q = sql if maxdop is None else f"{sql.rstrip().rstrip(';')} OPTION (MAXDOP {maxdop});"
    LAST_SQL["sql"], LAST_SQL["dop"] = q, maxdop
    cur.execute("SET STATISTICS XML ON")
    xml = None
    try:
        cur.execute(q)
        while True:
            d = cur.description
            if d and len(d) == 1 and "Showplan" in (d[0][0] or ""):
                r = cur.fetchone(); xml = r[0] if r else None
            elif d:
                while cur.fetchmany(10000):
                    pass
            if not cur.nextset():
                break
    finally:
        cur.execute("SET STATISTICS XML OFF")
    xml = xml or ""
    el = _re.search(r'ElapsedTime="(\d+)"', xml)
    cp = _re.search(r'CpuTime="(\d+)"', xml)
    dp = _re.search(r'DegreeOfParallelism="(\d+)"', xml)
    ar = _re.search(r'ActualRows(?:ForAllExecutions)?="(\d+)"', xml)
    ix = [i for i in _re.findall(r'Index="\[([^\]]+)\]"', xml) if i.startswith("ix_")]
    npr = _re.search(r'NonParallelPlanReason="([^"]+)"', xml)
    return dict(xml=xml, npr=(npr.group(1) if npr else ""),
                s=(int(el.group(1)) / 1000.0 if el else None),
                cpu=(int(cp.group(1)) / 1000.0 if cp else None),
                dop=(int(dp.group(1)) if dp else 1),
                par=('PhysicalOp="Parallelism"' in xml),
                idx=bool(ix),
                rows=(int(ar.group(1)) if ar else None))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets", default=",".join(list(INDEXED) + list(NOINDEX)))
    ap.add_argument("--limit", type=int, default=0, help="patterns per dataset (0 = all)")
    ap.add_argument("--seed", type=int, default=20261113)
    ap.add_argument("--out", default=_loc(_OLD_HERE, "results_campaign"))
    ap.add_argument("--blare-every", type=int, default=5,
                    help="measure the BLARE decomposition arms on every Nth query "
                         "(0 disables). Order is already shuffled, so every Nth is an "
                         "unbiased sample measured under identical conditions.")
    ap.add_argument("--keep-feedback", action="store_true",
                    help="leave CE_FEEDBACK/DOP_FEEDBACK on. Off by default: they adapt "
                         "plans and DOP across repeated executions, which would make a "
                         "7-execution-per-query campaign order-dependent")
    ap.add_argument("--qids", default="",
                    help="JSON list of qids: measure only these (a converter change re-measures "
                         "just the queries whose rewrite it changed)")
    ap.add_argument("--blare-from", default="",
                    help="with --qids: campaign directory whose blare_sampled flag each qid "
                         "keeps, so the BLARE sample is the same one as before")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    only = set(json.load(open(a.qids))) if a.qids else None

    for ds in a.datasets.split(","):
        blare_ref = {}
        if a.blare_from:
            blare_ref = {r["qid"]: r.get("blare_sampled") == "true" for r in csv.DictReader(
                open(os.path.join(a.blare_from, f"{ds}.csv"), encoding="utf-8"))}
        regime = "windex" if ds in INDEXED else "woindex"
        cols = INDEXED.get(ds) or NOINDEX[ds]
        path = os.path.join(a.out, f"{ds}.csv")
        done = set()
        if os.path.exists(path):
            done = {r["qid"] for r in csv.DictReader(open(path, encoding="utf-8"))}
        rows = [r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8"))
            if r["column"] in cols and not unsupported_reason(r["inst_regex"])]
        random.Random(a.seed).shuffle(rows)                 # unbiased at any cut-off
        if a.limit:
            rows = rows[:a.limit]
        rows = [r for r in rows if r["qid"] not in done and (only is None or r["qid"] in only)]
        if not rows:
            print(f"{ds}: nothing to do"); continue
        con, cur = M.connect(rows[0]["db"])
        if not a.keep_feedback:
            for knob in ("CE_FEEDBACK", "DOP_FEEDBACK", "MEMORY_GRANT_FEEDBACK_PERSISTENCE"):
                try:
                    cur.execute(f"ALTER DATABASE SCOPED CONFIGURATION SET {knob} = OFF")
                except Exception as e:
                    print(f"   could not disable {knob}: {str(e)[:60]}", flush=True)
        if regime == "windex":
            M.ensure_indexes(cur, ds, _L())
        _e, _c = engine_creds("sqlserver")
        eng = make_engine("sqlserver", _c); ec = eng.connect(rows[0]["db"])
        s1 = Stage1Converter(min_len=1, engine="sqlserver")
        ntok = _rt.set_column_newline(True)                 # sound rule: no data scan
        etok = _rt._ENGINE.set("sqlserver")                 # Stage 1 resets this on return;
        #   without pinning it here every literal rendered afterwards (the BLARE arms above
        #   all) uses the postgres branch of _sql_str and emits E'...\n...', which is not
        #   valid T-SQL and which nprefix then mis-quotes.
        types, t0, n = {}, time.time(), 0
        pdir = os.path.join(a.out, "plans"); os.makedirs(pdir, exist_ok=True)
        pfh = open(os.path.join(pdir, f"{ds}_{regime}.jsonl"), "a", encoding="utf-8")
        fh = open(path, "a", newline="", encoding="utf-8")
        w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
        if not done:
            w.writeheader(); fh.flush()
        print(f"\n=== {ds} [{regime}] {len(rows)} queries, cols={cols} ===", flush=True)
        try:
            for r in rows:
                tbl, col, pat = r["table"], r["column"], r["inst_regex"]
                if (tbl, col) not in types:
                    types[(tbl, col)] = M.get_coltypes(cur, tbl)
                lit = pat.replace("'", "''")
                oq = f"select * from {tbl} where regexp_like({col},N'{lit}')"
                rec = dict(qid=r["qid"], pattern_id=r["pattern_id"], dataset=ds, regime=regime,
                           table=tbl, column=col, inst_regex=pat)
                try:
                    c = s1.convert(oq)
                    if not c.translatable:
                        rec["status"] = "impossible"; w.writerow(rec); fh.flush(); continue
                    o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
                    rec.update(status=c.status, mechanism=o.mechanism,
                               like_terms=len(_re.findall(r"\bLIKE\b", o.optimized_query, _re.I)))
                except Exception as e:
                    rec.update(status="stage_error", error=f"{type(e).__name__}: {str(e)[:60]}")
                    w.writerow(rec); fh.flush(); continue
                plans = {}
                force = (regime == "woindex")
                so = nprefix(build_assign_any(oq, tbl, types[(tbl, col)], force))
                sr = nprefix(build_assign_any(o.optimized_query, tbl, types[(tbl, col)], force))
                try:
                    M.cold(cur)                              # reset, then one warming pass
                    cur.execute("SET STATISTICS XML OFF"); cur.execute(so)
                    while cur.nextset():
                        pass
                    for dname, dval in DOPS:
                        for tag, s in (("orig", so), ("rw", sr)):
                            m = measure(cur, s, dval)
                            for k in ("s", "cpu", "dop", "par", "idx", "npr"):
                                rec[f"{tag}_{dname}_{k}"] = m[k]
                            plans[f"{tag}_{dname}"] = m["xml"]
                            if dname == "free":
                                rec[f"{tag}_rows"] = m["rows"]
                    rec["rows_agree"] = str(rec.get("orig_rows") == rec.get("rw_rows")).lower()
                    # Sec 6.3: naive vs OFFSET 0 fence vs CASE, at free DOP. Only a partial
                    # rewrite carries both a prefilter and a residual regex to order.
                    rec["force_measured"] = str(c.status == "partial").lower()
                    if c.status == "partial":
                        body = (c.naive_query or "").split(" where ", 1)[-1]
                        mm = _re.search(r"\bAND\s+REGEXP_LIKE\b", body, _re.I)
                        if mm and len(_re.findall(r"REGEXP_LIKE", body, _re.I)) > 1:
                            mm = None               # branch split: not this comparison
                            rec["force_measured"] = "branch-split"
                        if mm and body[:mm.start()].count("(") != body[:mm.start()].count(")"):
                            mm = None               # unbalanced split, refuse rather than emit
                            rec["force_measured"] = "unsplittable"
                        if mm:
                            pf, rx = body[:mm.start()].strip(), body[mm.start() + 4:].strip()
                            forms = {
                                "naive":   f"select * from {tbl} where {pf} AND {rx}",
                                "case":    f"select * from {tbl} where "
                                           f"{force_case_where(pf, rx, engine='sqlserver')}",
                                "offset0": force_offset0_query(tbl, pf, rx, "*", "sqlserver"),
                            }
                            for fn, fq in forms.items():
                                try:
                                    fs = nprefix(build_assign_any(fq, tbl, types[(tbl, col)], force))
                                    mf = measure(cur, fs, None)
                                    for k in ("s", "cpu", "dop", "par", "idx"):
                                        rec[f"force_{fn}_{k}"] = mf[k]
                                    rec[f"force_{fn}_rows"] = mf["rows"]
                                    plans[f"force_{fn}"] = mf["xml"]
                                except Exception as e:
                                    try:
                                        with open(os.path.join(a.out, "errors.jsonl"), "a",
                                                  encoding="utf-8") as efh:
                                            efh.write(json.dumps({
                                                "qid": r["qid"], "dataset": ds, "regex": pat,
                                                "form": fn, "exception": str(e)[:300],
                                                "failing_sql": LAST_SQL["sql"]}) + "\n")
                                    except Exception:
                                        pass
                                    rec[f"force_{fn}_s"] = ""
                                    rec["error"] = (rec.get("error") or "") + f" force_{fn}:{str(e).split(chr(93))[-1][:40]}"
                            rec["force_rows_agree"] = str(len({rec.get(f"force_{f}_rows") for f in FORCE_FORMS}) == 1).lower()
                    # BLARE's decomposition as the prefilter source, same engine, same
                    # cache state as the original and rewrite just measured above.
                    do_blare = (blare_ref.get(r["qid"], False) if a.blare_from
                                else bool(a.blare_every and n % a.blare_every == 0))
                    rec["blare_sampled"] = str(do_blare).lower()
                    if do_blare:
                        for tag, mode in (("blare3", "3way"), ("blareM", "multi")):
                            bp = blare_predicate(pat, col, mode)
                            if tag == "blare3":
                                # 'direct' = BLARE extracted no usable literal and falls
                                # back to the unaided regex, which is its own third arm
                                rec["blare3_mode"] = "direct" if bp is None else mode
                            bq = oq if bp is None else f"select * from {tbl} where {bp}"
                            sb = nprefix(build_assign_any(bq, tbl, types[(tbl, col)], force))
                            for dname, dval in BLARE_DOPS:
                                mb = measure(cur, sb, dval)
                                for k in ("s", "cpu", "dop", "idx"):
                                    rec[f"{tag}_{dname}_{k}"] = mb[k]
                                if dname == "free":
                                    rec[f"{tag}_rows"] = mb["rows"]
                        rec["blare_rows_agree"] = str(
                            rec.get("orig_rows") == rec.get("blare3_rows") == rec.get("blareM_rows")).lower()
                except Exception as e:
                    rec["error"] = str(e).split("SQL Server]")[-1][:70]
                    try:
                        with open(os.path.join(a.out, "errors.jsonl"), "a",
                                  encoding="utf-8") as efh:
                            efh.write(json.dumps({
                                "qid": r["qid"], "dataset": ds, "regex": pat,
                                "status": rec.get("status"), "mechanism": rec.get("mechanism"),
                                "exception": str(e)[:400],
                                "failing_sql": LAST_SQL["sql"], "maxdop": LAST_SQL["dop"],
                            }) + "\n")
                    except Exception:
                        pass
                w.writerow(rec); fh.flush()
                if plans:
                    pfh.write(json.dumps({"qid": r["qid"], "dataset": ds, "regime": regime,
                                          "plans": plans}) + "\n")
                    pfh.flush()
                n += 1
                sp = ""
                if rec.get("orig_free_s") and rec.get("rw_free_s"):
                    sp = f"{rec['orig_free_s']/rec['rw_free_s']:7.2f}x"
                print(f"  [{n}/{len(rows)}] {r['qid']:14} {rec.get('status','?'):8} "
                      f"free {sp:>9}  orig {rec.get('orig_free_s','-')}s "
                      f"cpu {rec.get('orig_free_cpu','-')}s  ({time.time()-t0:.0f}s)", flush=True)
        finally:
            fh.close(); pfh.close()
            _rt._COL_NEWLINE.reset(ntok); _rt._ENGINE.reset(etok); con.close()
        print(f"{ds}: {n} queries in {(time.time()-t0)/60:.1f} min "
              f"({(time.time()-t0)/max(n,1):.1f}s/query)", flush=True)


class _L:
    def info(self, m): print("   " + m, flush=True)
    def warning(self, m): print("   " + m, flush=True)
    def error(self, m): print("   " + m, flush=True)


if __name__ == "__main__":
    main()
