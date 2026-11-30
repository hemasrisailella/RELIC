#!/usr/bin/env python3
"""
run_matrix_mss.py -- SQL Server 2025 port of the regex->LIKE run matrix.

Reuses ONLY engine-agnostic fields from the PostgreSQL windex results
(results/<ds>_windex.csv): qid/metadata, pattern lib_* features, and the exact
orig_query (regexp_like) + rw_query (LIKE rewrite). EVERYTHING engine-specific
is recomputed on SQL Server: row counts, plans, index usage, cold times,
selectivity, speedup, equivalence.

Per (non-declined) query, windex = optimizer's choice; woindex = WITH(INDEX(0))
forced heap scan (= no-index baseline). We never ASSUME regexp_like skips an
index -- we read each query's ACTUAL windex plan. Adaptive execution (2-4 cold
runs): always run orig+rw windex; re-run a forced-scan for woindex ONLY where the
windex plan actually used an index (else the plan is already a scan, so woindex is
provably identical to windex and is reused).
-> results/<ds>_windex.csv  (orig & rw, optimizer's choice)
-> results/<ds>_woindex.csv (orig & rw, forced scan / reused-scan)

The benchmarked query is the LITERAL `select * from ...` (recorded verbatim in the
output). To time it WITHOUT shipping millions of rows to the client -- which blocks
on ASYNC_NETWORK_IO and corrupts the time -- we execute the SAME plan server-side
and DISCARD the rows, exactly like Postgres `EXPLAIN (ANALYZE) SELECT *`: assign
EVERY column to a variable (`SELECT @c0=col0, @c1=col1, ... FROM t WHERE pred`).
Referencing all columns forces the identical scan / index-seek / key-lookup plan as
SELECT *, but the statement returns no rows. Under SET STATISTICS XML ON we read the
ACTUAL plan: QueryTimeStats ElapsedTime (server ms = cold_s), the real Index
Seek/Scan operators (actual index usage), ActualRows (matched rows), and subtree cost.

Cold cache per execution: CHECKPOINT; DBCC DROPCLEANBUFFERS.
Postgres-like semantics: databases loaded under Latin1_General_100_BIN2
(case-sensitive, binary) so LIKE / REGEXP_LIKE compare like Postgres.
Indexability is decided ON SQL SERVER (try to build; MAX columns fail -> scan-only).

Checkpointed/resumable (a qid is done when it appears in BOTH files) + logs/<ds>.log.
Usage: python3 experiments/campaign/harness.py <dataset> [--limit N]
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HARNESS = "harness"  # where HARNESS pointed in the working tree
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_LOG_DIR = "sqlserver/logs"  # where LOG_DIR pointed in the working tree
_OLD_PG_RES = "harness/results"  # where PG_RES pointed in the working tree
_OLD_PLAN_DIR = "sqlserver/plans"  # where PLAN_DIR pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_RES_DIR = "sqlserver/results"  # where RES_DIR pointed in the working tree
import os, re, sys, csv, json, time, logging
import pyodbc

csv.field_size_limit(2**31 - 1)
HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
HARNESS = _layout.virtual(_OLD_HARNESS)
pass
from target_columns import TARGET_COLUMNS                      # noqa

PG_RES = _layout.virtual(_OLD_PG_RES)                      # source of truth (agnostic cols)
RES_DIR = _layout.virtual(_OLD_RES_DIR); os.makedirs(RES_DIR, exist_ok=True)
PLAN_DIR = _layout.virtual(_OLD_PLAN_DIR); os.makedirs(PLAN_DIR, exist_ok=True)
LOG_DIR = _layout.virtual(_OLD_LOG_DIR); os.makedirs(LOG_DIR, exist_ok=True)

CS = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional'))
QUERY_TIMEOUT = 3600     # seconds; a pathological scan aborts -> exec_error, keep going

LIB_FEATS = ["length", "alternation_count", "charclass_count", "max_literal_run",
             "has_backref", "has_lookahead", "has_neg_class", "has_bounded_repeat",
             "anchored_start", "anchored_end", "complexity", "expected_direction",
             "num_like_branches"]
# identical schema to the PostgreSQL harness so downstream modeling consumes it 1:1
FIELDS = (["qid", "dataset", "index_state", "db", "table", "column", "kind", "pattern_id",
           "family", "source", "target_bin", "inst_mode", "translatability", "declined_stage1",
           "orig_query", "rw_query", "like_rewrite", "table_reltuples"]
          + ["lib_" + f for f in LIB_FEATS]
          + ["orig_cost", "orig_est_rows", "orig_node", "orig_index_used", "orig_index_name",
             "rw_cost", "rw_est_rows", "rw_node", "rw_index_used", "rw_index_name"]
          + ["orig_cold_s", "orig_actual_rows", "rw_cold_s", "rw_actual_rows",
             "actual_sel", "cold_speedup", "rows_equal", "benefit", "regress",
             "status", "plan_ref"])
# pattern-level (engine-agnostic) fields copied verbatim from the PG windex row
AGNOSTIC = (["qid", "dataset", "db", "table", "column", "kind", "pattern_id", "family",
             "source", "target_bin", "inst_mode", "translatability", "declined_stage1",
             "orig_query", "rw_query", "like_rewrite"] + ["lib_" + f for f in LIB_FEATS])


def setup_logger(ds):
    log = logging.getLogger("mss_" + ds); log.setLevel(logging.INFO); log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)-4s %(message)s", "%Y-%m-%d %H:%M:%S")
    for h in (logging.FileHandler(_loc(_OLD_LOG_DIR, f"{ds}.log")),
              logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt); log.addHandler(h)
    return log


def connect(db):
    c = pyodbc.connect(CS, autocommit=True)
    c.timeout = QUERY_TIMEOUT
    cur = c.cursor(); cur.execute(f"USE [{db}]")
    return c, cur


def table_rows(cur, tbl):
    cur.execute("SELECT SUM(row_count) FROM sys.dm_db_partition_stats "
                "WHERE object_id=OBJECT_ID(?) AND index_id IN (0,1)", tbl)
    r = cur.fetchone()
    return int(r[0]) if r and r[0] is not None else ""


def table_cols(cur, tbl):
    cur.execute("SELECT name FROM sys.columns WHERE object_id=OBJECT_ID(?) ORDER BY column_id", tbl)
    return [r[0] for r in cur.fetchall()]


def ensure_indexes(cur, ds, log):
    """Try to build a nonclustered B-tree on every target column of this dataset.
    Indexability is decided HERE (on SQL Server): bounded (N)VARCHAR/(N)CHAR build
    fine; (N)VARCHAR(MAX) raise -> caught and left scan-only. Idempotent."""
    cols = [(t, c) for (_id, ds2, _db, t, c, _k) in TARGET_COLUMNS if ds2 == ds]
    for tbl, col in cols:
        idx = f"ix_{tbl}_{col}"
        try:
            cur.execute(f"SELECT INDEXPROPERTY(OBJECT_ID('{tbl}'),'{idx}','IndexID')")
            if cur.fetchone()[0] is not None:
                log.info(f"  index present on {tbl}.{col}: {idx}"); continue
            t0 = time.time()
            cur.execute(f"CREATE NONCLUSTERED INDEX [{idx}] ON [{tbl}]([{col}])")
            log.info(f"  built {idx} on {tbl}.{col} in {time.time()-t0:.1f}s")
        except Exception as e:
            log.info(f"  SKIP index on {tbl}.{col}: {str(e).splitlines()[0][:110]} "
                     f"-> scan-only in both regimes")


def get_coltypes(cur, tbl):
    """[(col_name, tsql_decl_type)] for every column, to DECLARE assignment variables
    that hold each column's value (forces the plan to read all columns like SELECT *)."""
    cur.execute("""SELECT c.name, ty.name, c.max_length, c.precision, c.scale
                   FROM sys.columns c JOIN sys.types ty ON c.user_type_id=ty.user_type_id
                   WHERE c.object_id=OBJECT_ID(?) ORDER BY c.column_id""", tbl)
    out = []
    for nm, tn, ml, pr, sc in cur.fetchall():
        tn = tn.lower()
        if tn in ("nvarchar", "nchar"):
            dt = f"NVARCHAR({'max' if ml == -1 else ml // 2})"
        elif tn in ("varchar", "char"):
            dt = f"VARCHAR({'max' if ml == -1 else ml})"
        elif tn in ("decimal", "numeric"):
            dt = f"DECIMAL({pr},{sc})"
        elif tn in ("datetime2", "time", "datetimeoffset"):
            dt = f"{tn.upper()}({sc})"
        else:
            dt = tn.upper()
        out.append((nm, dt))
    return out


PRED_RE = re.compile(r"(?is)^\s*select\s+\*\s+from\s+\[?\w+\]?\s+where\s+(.*?)\s*;?\s*$")


def parse_pred(sql):
    """Everything after WHERE in `select * from <tbl> where <pred>`."""
    m = PRED_RE.match(sql)
    return m.group(1) if m else None


def build_assign(tbl, pred, coltypes, force_scan):
    """EXPLAIN-ANALYZE-equivalent: run the SELECT * plan (all columns referenced) but
    discard rows via variable assignment. force_scan adds WITH(INDEX(0)) = heap scan."""
    decls = ", ".join(f"@c{i} {dt}" for i, (nm, dt) in enumerate(coltypes))
    assigns = ", ".join(f"@c{i}=[{nm}]" for i, (nm, dt) in enumerate(coltypes))
    hint = " WITH (INDEX(0))" if force_scan else ""
    return f"DECLARE {decls}; SELECT {assigns} FROM [{tbl}]{hint} WHERE {pred};"


def cold(cur):
    cur.execute("CHECKPOINT"); cur.execute("DBCC DROPCLEANBUFFERS")


def run_xml(cur, sql):
    """Run a query-assignment batch cold under STATISTICS XML (no rows returned) and
    parse the ACTUAL plan. Returns dict(cold_s, wall_s, actual_rows, node, cost,
    est_rows, index_used, index_name, xml)."""
    cold(cur)
    cur.execute("SET STATISTICS XML ON")
    xml = None
    t0 = time.perf_counter()
    cur.execute(sql)
    while True:
        d = cur.description
        if d and len(d) == 1 and "Showplan" in (d[0][0] or ""):
            row = cur.fetchone()
            xml = row[0] if row else None
        elif d:
            while True:
                if not cur.fetchmany(10000):
                    break
        if not cur.nextset():
            break
    wall = time.perf_counter() - t0
    cur.execute("SET STATISTICS XML OFF")
    xml = xml or ""
    el = re.search(r'ElapsedTime="(\d+)"', xml)               # server execution ms
    cost = re.search(r'StatementSubTreeCost="([\d.eE+-]+)"', xml)
    rel = re.search(r'<RelOp[^>]*PhysicalOp="([^"]+)"[^>]*EstimateRows="([\d.eE+-]+)"', xml)
    arows = re.search(r'ActualRows(?:ForAllExecutions)?="(\d+)"', xml)
    ours = re.findall(r'Index="\[([^\]]+)\]"', xml)
    ours = [i for i in ours if i.startswith("ix_")]
    return dict(
        cold_s=(int(el.group(1)) / 1000.0 if el else (wall if wall else "")),
        wall_s=round(wall, 4),
        actual_rows=(int(arows.group(1)) if arows else ""),
        node=(rel.group(1) if rel else ""),
        cost=(float(cost.group(1)) if cost else ""),
        est_rows=(int(float(rel.group(2))) if rel else ""),
        index_used=("Yes" if ours else "No"),
        index_name=(ours[0] if ours else ""),
        xml=xml)


def fill(row, prefix, o, t):
    """Populate a regime's orig_/rw_ engine-specific fields from two run_xml dicts."""
    for pre, r in (("orig_", o), ("rw_", t)):
        row[pre + "cost"] = r["cost"]; row[pre + "est_rows"] = r["est_rows"]
        row[pre + "node"] = r["node"]; row[pre + "index_used"] = r["index_used"]
        row[pre + "index_name"] = r["index_name"]
    row["orig_cold_s"] = round(o["cold_s"], 4) if isinstance(o["cold_s"], float) else o["cold_s"]
    row["rw_cold_s"] = round(t["cold_s"], 4) if isinstance(t["cold_s"], float) else t["cold_s"]
    row["orig_actual_rows"] = o["actual_rows"]; row["rw_actual_rows"] = t["actual_rows"]
    co, ct = o["cold_s"], t["cold_s"]
    if isinstance(co, float) and isinstance(ct, float) and co > 0 and ct > 0:
        sp = co / ct
        row["cold_speedup"] = round(sp, 4)
        row["benefit"] = "true" if sp > 1.05 else "false"
        row["regress"] = "true" if sp < 0.95 else "false"
        row["status"] = "ok"
    else:
        row["status"] = "exec_error"
    row["rows_equal"] = ("true" if o["actual_rows"] == t["actual_rows"]
                         and o["actual_rows"] != "" else "false")


def main():
    args = sys.argv[1:]
    if not args:
        print("usage: run_matrix_mss.py <dataset> [--limit N]"); return
    ds = args[0]
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else None
    log = setup_logger(ds)

    src = _loc(_OLD_PG_RES, f"{ds}_windex.csv")
    pg = list(csv.DictReader(open(src, encoding="utf-8")))
    db_name = pg[0]["db"]
    conn, cur = connect(db_name)

    log.info(f"START {ds} db={db_name}: {len(pg)} queries; building indexes ...")
    ensure_indexes(cur, ds, log)

    wi_path = _loc(_OLD_RES_DIR, f"{ds}_windex.csv")
    wo_path = _loc(_OLD_RES_DIR, f"{ds}_woindex.csv")
    wi_plan = _loc(_OLD_PLAN_DIR, f"{ds}_windex.jsonl")
    wo_plan = _loc(_OLD_PLAN_DIR, f"{ds}_woindex.jsonl")

    def done_set(p):
        return {r["qid"] for r in csv.DictReader(open(p, encoding="utf-8"))} if os.path.exists(p) else set()
    done = done_set(wi_path) & done_set(wo_path)

    def opener(p):
        fresh = not os.path.exists(p)
        f = open(p, "a", newline="", encoding="utf-8")
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        if fresh:
            w.writeheader(); f.flush()
        return f, w
    wi_f, wi_w = opener(wi_path); wo_f, wo_w = opener(wo_path)
    wi_pf = open(wi_plan, "a", encoding="utf-8"); wo_pf = open(wo_plan, "a", encoding="utf-8")

    rows_tot = {}                                   # table -> total rows (cache)
    coltypes_cache = {}                              # table -> [(col, decl_type)]
    todo = [r for r in pg if r["qid"] not in done]
    if limit:
        todo = todo[:limit]
    log.info(f"{len(todo)} to run ({len(done)} already done)")

    t0 = time.time()
    for i, pr in enumerate(todo, 1):
        qid = pr["qid"]; tbl = pr["table"]; col = pr["column"]
        base = {k: pr.get(k, "") for k in AGNOSTIC}
        if tbl not in rows_tot:
            rows_tot[tbl] = table_rows(cur, tbl)
        base["table_reltuples"] = rows_tot[tbl]

        # stage-1 declined (engine-agnostic decision, reused): no execution
        if pr["translatability"] == "none":
            for w, st in ((wi_w, "windex"), (wo_w, "woindex")):
                row = dict(base); row["index_state"] = st
                row["declined_stage1"] = "true"; row["status"] = "declined"
                w.writerow(row)
            wi_f.flush(); wo_f.flush()
            log.info(f"[{i}/{len(todo)}] {qid} {tbl}.{col} DECLINED (none)")
            continue

        oq = pr["orig_query"].rstrip(";").strip()
        rq = pr["rw_query"].rstrip(";").strip()
        pred_o, pred_r = parse_pred(oq), parse_pred(rq)
        ct = coltypes_cache.setdefault(tbl, get_coltypes(cur, tbl))
        try:
            if pred_o is None or pred_r is None:
                raise ValueError(f"unparseable query: {oq[:80]!r}")
            o_wi = run_xml(cur, build_assign(tbl, pred_o, ct, False))   # windex: optimizer's choice
            r_wi = run_xml(cur, build_assign(tbl, pred_r, ct, False))
            # woindex: force a scan ONLY where the windex plan ACTUALLY used an index.
            # regexp_like is opaque -> its windex plan is already a scan, so orig-woindex
            # is provably identical and is reused (no redundant re-run). Never assumed:
            # the decision reads each query's real actual-plan index usage.
            o_wo = run_xml(cur, build_assign(tbl, pred_o, ct, True)) if o_wi["index_used"] == "Yes" else o_wi
            r_wo = run_xml(cur, build_assign(tbl, pred_r, ct, True)) if r_wi["index_used"] == "Yes" else r_wi
        except Exception as e:
            log.exception(f"[{i}/{len(todo)}] {qid} EXEC ERROR: {e}")
            try:            # reconnect: a timeout/kill can poison the session
                conn.close()
            except Exception:
                pass
            conn, cur = connect(db_name)
            for w, st in ((wi_w, "windex"), (wo_w, "woindex")):
                row = dict(base); row["index_state"] = st
                row["status"] = f"error:{type(e).__name__}"; w.writerow(row)
            wi_f.flush(); wo_f.flush()
            continue

        sel_tot = rows_tot[tbl]
        for w, pf, st, o, t in ((wi_w, wi_pf, "windex", o_wi, r_wi),
                                (wo_w, wo_pf, "woindex", o_wo, r_wo)):
            row = dict(base); row["index_state"] = st; row["declined_stage1"] = "false"
            fill(row, st, o, t)
            row["actual_sel"] = (round(o["actual_rows"] / sel_tot, 8)
                                 if isinstance(sel_tot, int) and sel_tot
                                 and isinstance(o["actual_rows"], int) else "")
            row["plan_ref"] = qid
            w.writerow(row)
            pf.write(json.dumps({"qid": qid, "orig_plan": o["xml"], "rw_plan": t["xml"]}) + "\n")
            pf.flush()
        wi_f.flush(); wo_f.flush()
        log.info(f"[{i}/{len(todo)}] {qid} {tbl}.{col} bin={pr['target_bin']} "
                 f"WIN orig={row_get(o_wi)}/{o_wi['index_used']} rw={row_get(r_wi)}/{r_wi['index_used']} "
                 f"sp={ratio(o_wi,r_wi)} | WO orig={row_get(o_wo)} rw={row_get(r_wo)} "
                 f"sp={ratio(o_wo,r_wo)} rows={o_wi['actual_rows']}/{r_wi['actual_rows']}")
        if i % 10 == 0 or i == len(todo):
            el = time.time() - t0
            log.info(f"PROGRESS {i}/{len(todo)} {el/i:.1f}s/q ETA {el/i*(len(todo)-i)/3600:.2f}h")

    for f in (wi_f, wo_f, wi_pf, wo_pf):
        f.close()
    conn.close()
    log.info(f"DONE {ds} -> {wi_path} , {wo_path}")


def row_get(r):
    v = r["cold_s"]
    return f"{v:.3f}s" if isinstance(v, float) else str(v)


def ratio(o, t):
    co, ct = o["cold_s"], t["cold_s"]
    return f"{co/ct:.2f}" if isinstance(co, float) and isinstance(ct, float) and ct > 0 else "-"


if __name__ == "__main__":
    main()
