#!/usr/bin/env python3
"""SQL Server's own options as baselines, plus a prefilter-only RELIC.

What the engine can already do without RELIC:
  orig            REGEXP_LIKE as written
  hint_min        + ASSUME_FIXED_MIN_SELECTIVITY_FOR_REGEXP   (0.5% instead of the 9% guess)
  hint_max        + ASSUME_FIXED_MAX_SELECTIVITY_FOR_REGEXP   (50%)
  orig_dop1       the original forced serial
  orig_dop8       the original at a fixed degree
  ce_feedback     the original with CE feedback left ON (the campaign disables it)
and one RELIC ablation:
  prefilter_only  the LIKE prefilter WITHOUT the residual regex -- unsound on its own, so
                  its row count is reported to show how much the residual actually removes
  rw              the deployed rewrite, for reference

Warm, free DOP unless stated. Stratified sample across all 10 datasets.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, math, time, random, argparse, re as _re, statistics as st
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

# default: seven of the datasets; bird, us_acc and imdb are passed with --datasets
DATASETS = ["dsb", "tpcds", "enron", "dblp", "prosite", "webpages", "tpch"]
HINT_MIN = "OPTION (USE HINT('ASSUME_FIXED_MIN_SELECTIVITY_FOR_REGEXP'))"
HINT_MAX = "OPTION (USE HINT('ASSUME_FIXED_MAX_SELECTIVITY_FOR_REGEXP'))"


def warm(cur, sql):
    """One discarded warm-up execution, then one measured WARM execution.

    M.run_xml begins with CHECKPOINT + DBCC DROPCLEANBUFFERS, i.e. it measures COLD. An
    earlier version called it directly after the warm-up, which flushed the very pages the
    warm-up had loaded, so every arm was timed cold (its originals ran 2.3x slower than the
    campaign's warm ones). The flush is suppressed for the measured run only."""
    cur.execute("SET STATISTICS XML OFF"); cur.execute(sql)
    while cur.nextset(): pass
    _cold = M.cold
    M.cold = lambda _cur: None
    try:
        return M.run_xml(cur, sql)
    finally:
        M.cold = _cold


def opt(sql, clause):
    return sql.rstrip().rstrip(";") + " " + clause + ";"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40, help="queries per dataset")
    ap.add_argument("--seed", type=int, default=20261118)
    ap.add_argument("--datasets", default=",".join(DATASETS))
    a = ap.parse_args()
    out = []
    for ds in a.datasets.split(","):
        rows = [r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", ds + ".csv"), encoding="utf-8"))
            if not unsupported_reason(r["inst_regex"])]
        random.Random(a.seed).shuffle(rows)
        con, cur = M.connect(rows[0]["db"]); M.ensure_indexes(cur, ds, _L())
        for knob in ("CE_FEEDBACK", "DOP_FEEDBACK"):
            try: cur.execute("ALTER DATABASE SCOPED CONFIGURATION SET %s = OFF" % knob)
            except Exception: pass
        _e, _c = engine_creds("sqlserver"); eng = make_engine("sqlserver", _c)
        ec = eng.connect(rows[0]["db"])
        ntok = _rt.set_column_newline(True); etok = _rt._ENGINE.set("sqlserver")
        s1 = Stage1Converter(min_len=1, engine="sqlserver")
        types, n = {}, 0
        print("=== %s ===" % ds, flush=True)
        for r in rows:
            if n >= a.n: break
            tbl, col, pat = r["table"], r["column"], r["inst_regex"]
            lit = pat.replace("'", "''")
            oq = "select * from %s where regexp_like(%s,N'%s')" % (tbl, col, lit)
            try:
                c = s1.convert(oq)
                if not c.translatable: continue
                o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
            except Exception:
                continue
            if (tbl, col) not in types: types[(tbl, col)] = M.get_coltypes(cur, tbl)
            body = (c.naive_query or "").split(" where ", 1)[-1]
            mm = _re.search(r"\bAND\s+REGEXP_LIKE\b", body, _re.I)
            pf_only = body[:mm.start()].strip() if (mm and c.status == "partial"
                      and len(_re.findall(r"REGEXP_LIKE", body, _re.I)) == 1) else None
            rec = dict(ds=ds, qid=r["qid"], status=c.status, mechanism=o.mechanism)
            arms = {
                "orig":    nprefix(build_assign_any(oq, tbl, types[(tbl, col)], False)),
                "rw":      nprefix(build_assign_any(o.optimized_query, tbl, types[(tbl, col)], False)),
            }
            if pf_only:
                arms["prefilter_only"] = nprefix(build_assign_any(
                    "select * from %s where %s" % (tbl, pf_only), tbl, types[(tbl, col)], False))
            try:
                for k, q in arms.items():
                    res = warm(cur, q); rec[k + "_s"], rec[k + "_rows"] = res["cold_s"], res["actual_rows"]
                base = arms["orig"]
                for k, clause in (("hint_min", HINT_MIN), ("hint_max", HINT_MAX),
                                  ("orig_dop1", "OPTION (MAXDOP 1)"), ("orig_dop8", "OPTION (MAXDOP 8)")):
                    res = warm(cur, opt(base, clause)); rec[k + "_s"] = res["cold_s"]
                cur.execute("ALTER DATABASE SCOPED CONFIGURATION SET CE_FEEDBACK = ON")
                res = warm(cur, base); rec["ce_feedback_s"] = res["cold_s"]
                cur.execute("ALTER DATABASE SCOPED CONFIGURATION SET CE_FEEDBACK = OFF")
            except Exception as e:
                rec["error"] = str(e).split("SQL Server]")[-1][:70]
            out.append(rec); n += 1
            print("   [%d/%d] %-13s orig %7.3f rw %7.3f hmin %7.3f hmax %7.3f dop1 %7.3f ce %7.3f" % (
                n, a.n, r["qid"], rec.get("orig_s") or -1, rec.get("rw_s") or -1,
                rec.get("hint_min_s") or -1, rec.get("hint_max_s") or -1,
                rec.get("orig_dop1_s") or -1, rec.get("ce_feedback_s") or -1), flush=True)
            json.dump(out, open(_loc(_OLD_HERE, "native_baselines_%s.json" % "_".join(a.datasets.split(",")[:2])), "w"), indent=1)
        _rt._COL_NEWLINE.reset(ntok); _rt._ENGINE.reset(etok); con.close()
    report(out)


def report(out):
    def geo(v): return math.exp(sum(math.log(x) for x in v) / len(v)) if v else float("nan")
    ok = [r for r in out if not r.get("error") and r.get("orig_s")]
    print("\n==== native baselines, n=%d ====" % len(ok))
    print("   %-16s %10s %10s" % ("arm", "geo vs orig", "median"))
    for k in ("rw", "hint_min", "hint_max", "orig_dop1", "orig_dop8", "ce_feedback"):
        v = [r["orig_s"] / max(r[k + "_s"], 0.001) for r in ok if r.get(k + "_s")]
        if v: print("   %-16s %9.2fx %9.2fx" % (k, geo(v), st.median(v)))
    po = [r for r in ok if r.get("prefilter_only_s")]
    if po:
        print("\n   prefilter-only (UNSOUND alone), n=%d" % len(po))
        print("      geo vs orig %.2fx" % geo([r["orig_s"] / max(r["prefilter_only_s"], 0.001) for r in po]))
        print("      vs full rewrite %.2fx faster" % geo([r["rw_s"] / max(r["prefilter_only_s"], 0.001) for r in po]))
        extra = [r["prefilter_only_rows"] - r["orig_rows"] for r in po
                 if r.get("prefilter_only_rows") is not None and r.get("orig_rows") is not None]
        if extra:
            print("      false positives the residual removes: median %d, %d/%d queries have any"
                  % (st.median(extra), sum(1 for x in extra if x > 0), len(extra)))


class _L:
    def info(self, m): pass
    def warning(self, m): pass
    def error(self, m): print(m)


if __name__ == "__main__":
    main()
