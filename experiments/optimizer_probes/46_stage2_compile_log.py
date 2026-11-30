#!/usr/bin/env python3
"""Why Stage 2 and the rewrite's compilation have long tails (Table "Overhead per query"): Stage 2 run on
chosen queries with every SHOWPLAN_XML compilation it issues logged -- the statement, its wall time and
the CompileTime the server reports -- plus compile-only probes that take prosite_1002's rewrite apart
(the LIKE alone, the REGEXP alone, and the LIKE with its bracket classes replaced by '_'). Compile-only:
nothing is executed. The server now carries full-scan statistics (2026-11-28), unlike at the overhead run.

  python3 experiments/optimizer_probes/46_stage2_compile_log.py   -> optimizer_probes/stage2_compile_log.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, glob, json, time, re
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
from relic.stage2_optimize import Stage2Optimizer
from relic.engines import make_engine
from relic.config import engine_creds
import gate_features as G

QIDS = ["prosite_1002", "prosite_1067", "dsb_1014", "webpages_1002"]
camp = {r["qid"]: r for f in glob.glob(_loc(_OLD_SS, "campaign_final", "*.csv")) for r in csv.DictReader(open(f, encoding="utf-8"))}
out = {"stage2": {}, "probes": []}
for q in QIDS:
    r = camp[q]; db = G.DB[r["dataset"]]
    _e, _c = engine_creds("sqlserver"); eng = make_engine("sqlserver", _c); ec = eng.connect(db)
    log = []; orig = eng._showplan
    def logged(conn, query, _orig=orig, _log=log):
        t0 = time.perf_counter(); x = _orig(conn, query); dt = time.perf_counter() - t0
        m = re.search(r'CompileTime="(\d+)"', x or ""); _log.append(dict(sql=query[:300], wall_ms=round(1000 * dt, 1), server_ms=int(m.group(1)) if m else None))
        return x
    eng._showplan = logged
    _rt.set_column_newline(True); _rt._ENGINE.set("sqlserver")
    s1 = Stage1Converter(min_len=1, engine="sqlserver")
    oq = f"select * from {r['table']} where regexp_like({r['column']},N'{r['inst_regex'].replace(chr(39), chr(39) * 2)}')"
    c = s1.convert(oq); _rt._ENGINE.set("sqlserver")
    t0 = time.perf_counter(); o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c); dt = time.perf_counter() - t0
    out["stage2"][q] = dict(status=c.status, mechanism=o.mechanism, total_ms=round(1000 * dt, 1), compiles=len(log),
                            compile_wall_ms=round(sum(x["wall_ms"] for x in log), 1), log=log)
    print(f"{q:14} {c.status:8} -> {o.mechanism:7} Stage 2 {1000 * dt:8.1f} ms, {len(log)} compilations, {sum(x['wall_ms'] for x in log):8.1f} ms in them")
    for x in log:
        print(f"      {x['wall_ms']:8.1f} ms (server {x['server_ms']})  {x['sql'][:140]}")

# take prosite_1002's rewrite apart
con, cur = M.connect("prosite")
def compile_ms(sql):
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        t0 = time.perf_counter(); cur.execute(sql); x = cur.fetchone()[0]; dt = time.perf_counter() - t0
        while cur.nextset(): pass
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    m = re.search(r'CompileTime="(\d+)"', x); return round(1000 * dt, 1), int(m.group(1)) if m else None
like = "sequence LIKE N'%[A-Z][ACDEFGHIKLMNPQRSTVWY]%L%T%[A-Z][A-Z]%'"
rx = camp["prosite_1002"]["inst_regex"].replace("'", "''")
for name, where in (("LIKE alone", like),
                    ("REGEXP alone", f"REGEXP_LIKE(sequence, N'{rx}')"),
                    ("LIKE, classes as _", "sequence LIKE N'%__%L%T%__%'"),
                    ("LIKE, one class", "sequence LIKE N'%[A-Z]%L%T%'"),
                    ("LIKE, no classes", "sequence LIKE N'%L%T%'"),
                    ("LIKE AND REGEXP", f"{like} AND REGEXP_LIKE(sequence, N'{rx}')")):
    for rep in range(2):                                   # twice: the second shows whether a cache helps
        w, s = compile_ms(f"SELECT * FROM protein_seq WHERE {where} OPTION (RECOMPILE)")
        out["probes"].append(dict(probe=name, rep=rep, wall_ms=w, server_ms=s))
        print(f"  {name:20} rep {rep}: {w:8.1f} ms (server {s})")
json.dump(out, open(_loc(_OLD_HERE, "stage2_compile_log.json"), "w"), indent=1)
