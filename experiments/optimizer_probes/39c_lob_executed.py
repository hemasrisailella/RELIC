#!/usr/bin/env python3
"""Probe 39, executed: two originals each on dsb item, tpcds customer and tpch part (seed 7), run
warm (one discarded warm-up) as the table is and with an empty NVARCHAR(MAX) column added inside
BEGIN TRAN ... ROLLBACK. Records the plan's operators, the chosen and the MAXDOP 1 cost, the largest
AvgRowSize, and from the ACTUAL plan the degree of parallelism, elapsed time and rows.
  python3 experiments/optimizer_probes/39c_lob_executed.py      # writes lob_executed.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import json
import importlib.util, re, random
spec = importlib.util.spec_from_file_location("p39", _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "39_lob_column_added.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
M = m.M
def showplan(cur, sql):
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); docs = []
        while True:
            if cur.description: docs += [str(r[0]) for r in cur.fetchall() if r and r[0]]
            if not cur.nextset(): break
    finally: cur.execute("SET SHOWPLAN_XML OFF")
    return next(d for d in docs if 'StatementType="SELECT"' in d)
def ops(x):
    return " > ".join(f"{a}{'(par)' if p in ('true','1') else ''}" for a, p in re.findall(r'<RelOp [^>]*?PhysicalOp="([^"]+)"[^>]*?Parallel="(\w+)"', x))
cost = lambda x: float(re.search(r'StatementSubTreeCost="([\d.eE+-]+)"', x)[1])
rsz = lambda x: max(float(v) for v in re.findall(r'AvgRowSize="([\d.]+)"', x))
def run_actual(cur, sql):
    cur.execute(sql)                         # warm-up
    while cur.nextset(): pass
    old = M.cold; M.cold = lambda c: None
    try: r = M.run_xml(cur, sql)
    finally: M.cold = old
    dop = re.search(r'<QueryPlan [^>]*DegreeOfParallelism="(\d+)"', r["xml"])
    return r["cold_s"], int(dop[1]) if dop else 0, r["actual_rows"]
OUT = []
for ds, db, tbl in (("dsb", "dsb_10gb", "item"), ("tpcds", "tpc_ds_10gb", "customer"), ("tpch", "tpch_10gb", "part")):
    qs = [q for q in m.load(ds) if q["table"] == tbl]; random.Random(7).shuffle(qs); qs = qs[:2]
    con, cur = M.connect(db)
    for q in qs:
        res = {}
        for state in ("base", "max"):
            if state == "max":
                cur.execute("BEGIN TRAN"); cur.execute(f"ALTER TABLE [{tbl}] ADD [lob_probe] NVARCHAR(MAX) NULL")
            try:
                s, ncol = m.stmt(cur, tbl, q["orig"])
                x = showplan(cur, s); xs = showplan(cur, s.rstrip(";") + " OPTION (MAXDOP 1);")
                t, dop, rows = run_actual(cur, s)
                res[state] = (ncol, ops(x), cost(x), cost(xs), rsz(x), t, dop, rows)
            finally:
                cur.execute("IF @@TRANCOUNT > 0 ROLLBACK TRAN")
        OUT.append(dict(qid=q["qid"], table=tbl, **{st: dict(zip(("ncol","plan","cost","serial_cost","avg_row_size","elapsed_s","dop","rows"), v)) for st, v in res.items()}))
        print(f"\n{q['qid']} {tbl}.{q['column']}  {q['orig'][q['orig'].upper().index('WHERE'):][:70]}")
        for st, (ncol, o, c, cs, rs, t, dop, rows) in res.items():
            print(f"  {st:4} cols={ncol:2} plan: {o}")
            print(f"       chosen cost={c:.2f}  serial(MAXDOP 1) cost={cs:.2f}  AvgRowSize={rs:.0f}  | executed: DOP={dop} elapsed={t:.3f}s rows={rows}")
    cur.execute("SELECT COUNT(*) FROM sys.columns WHERE name='lob_probe'"); print(f"{db}: lob_probe columns left = {cur.fetchone()[0]}")
    con.close()

json.dump(OUT, open(_loc("sqlserver/optimizer_probes", "lob_executed.json"), "w"), indent=1)
