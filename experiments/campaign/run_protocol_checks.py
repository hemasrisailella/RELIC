#!/usr/bin/env python3
"""Protocol checks (repeatability, drift, instrumentation) on a random sample of campaign queries.

For each sampled query, warm (one discarded warm-up per statement):
  * repeatability : the original and the deployed rewrite are each measured TWICE in the same
                    session (STATISTICS XML elapsed + CPU) -> run-to-run variation
  * drift         : the re-measured original against the campaign's orig_free_s -> how much a
                    later session differs, since the warm rewrite cells come from a later session
  * instrumentation: client-side wall-clock time of the same statement with SET STATISTICS XML
                    ON and OFF (two runs each) -> the overhead of reading the actual plan
--tag labels the run: its rows go to <tag>_<dataset>.csv and carry the tag.

  python3 experiments/campaign/run_protocol_checks.py --datasets dsb,tpch --n 30 --tag A
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, time, random, argparse, re as _re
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


def warmup(cur, sql):
    cur.execute("SET STATISTICS XML OFF"); cur.execute(sql)
    while cur.nextset():
        pass


def wall(cur, sql):
    """Client-side wall-clock time of one execution with STATISTICS XML OFF."""
    cur.execute("SET STATISTICS XML OFF")
    t = time.perf_counter(); cur.execute(sql)
    while True:
        if cur.description:
            while cur.fetchmany(10000):
                pass
        if not cur.nextset():
            break
    return time.perf_counter() - t


def wall_xml(cur, sql):
    t = time.perf_counter(); m = RC.measure(cur, sql, None); return time.perf_counter() - t, m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets", required=True)
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--seed", type=int, default=20261119)
    ap.add_argument("--campaign", default=_loc(_OLD_HERE, "campaign_final"))
    ap.add_argument("--out", default=_loc(_OLD_HERE, "results_protocol"))
    a = ap.parse_args(); os.makedirs(a.out, exist_ok=True)
    for ds in a.datasets.split(","):
        camp = [r for r in csv.DictReader(open(os.path.join(a.campaign, f"{ds}.csv"), encoding="utf-8"))
                if r["status"] in ("complete", "partial")]
        random.Random(f"{a.seed}|{ds}").shuffle(camp)
        camp = camp[:a.n]
        inst = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8"))}
        regime = "windex" if ds in RC.INDEXED else "woindex"
        con, cur = M.connect(inst[camp[0]["qid"]]["db"])
        for knob in ("CE_FEEDBACK", "DOP_FEEDBACK", "MEMORY_GRANT_FEEDBACK_PERSISTENCE"):
            try: cur.execute(f"ALTER DATABASE SCOPED CONFIGURATION SET {knob} = OFF")
            except Exception: pass
        _e, _c = engine_creds("sqlserver"); eng = make_engine("sqlserver", _c)
        ec = eng.connect(inst[camp[0]["qid"]]["db"])
        s1 = Stage1Converter(min_len=1, engine="sqlserver")
        _rt.set_column_newline(True); _rt._ENGINE.set("sqlserver")
        force, types = (regime == "woindex"), {}
        path = os.path.join(a.out, f"{a.tag}_{ds}.csv")
        fields = ["qid", "dataset", "tag", "campaign_orig_s", "orig1_s", "orig2_s", "orig1_cpu", "orig2_cpu",
                  "rw1_s", "rw2_s", "rw1_cpu", "rw2_cpu", "orig_wall_xml", "orig_wall_plain",
                  "rw_wall_xml", "rw_wall_plain", "error"]
        fh = open(path, "w", newline=""); w = csv.DictWriter(fh, fieldnames=fields); w.writeheader()
        t0 = time.time()
        for i, cr in enumerate(camp, 1):
            tbl, col, pat = cr["table"], cr["column"], cr["inst_regex"]
            if (tbl, col) not in types:
                types[(tbl, col)] = M.get_coltypes(cur, tbl)
            oq = f"select * from {tbl} where regexp_like({col},N'{pat.replace(chr(39), chr(39) * 2)}')"
            rec = dict(qid=cr["qid"], dataset=ds, tag=a.tag, campaign_orig_s=cr["orig_free_s"])
            try:
                c = s1.convert(oq); _rt._ENGINE.set("sqlserver")
                o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
                _rt._ENGINE.set("sqlserver")
                so = nprefix(build_assign_any(oq, tbl, types[(tbl, col)], force))
                sr = nprefix(build_assign_any(o.optimized_query, tbl, types[(tbl, col)], force))
                for tag, sql in (("orig", so), ("rw", sr)):
                    warmup(cur, sql)
                    m1 = RC.measure(cur, sql, None); m2 = RC.measure(cur, sql, None)
                    rec[f"{tag}1_s"], rec[f"{tag}2_s"] = m1["s"], m2["s"]
                    rec[f"{tag}1_cpu"], rec[f"{tag}2_cpu"] = m1["cpu"], m2["cpu"]
                    rec[f"{tag}_wall_xml"] = min(wall_xml(cur, sql)[0] for _ in range(2))
                    rec[f"{tag}_wall_plain"] = min(wall(cur, sql) for _ in range(2))
            except Exception as e:
                rec["error"] = str(e)[:120]
            w.writerow(rec); fh.flush()
            print(f"  [{ds} {i}/{len(camp)}] {cr['qid']:14} orig {rec.get('orig1_s')}/{rec.get('orig2_s')} "
                  f"(campaign {cr['orig_free_s']}) rw {rec.get('rw1_s')}/{rec.get('rw2_s')}  ({time.time() - t0:.0f}s)",
                  flush=True)
        fh.close(); con.close()


if __name__ == "__main__":
    main()
