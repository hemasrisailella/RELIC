#!/usr/bin/env python3
"""Follow-up to probe 39: is it the large-object TYPE or the WIDTH of the added column? Compile-only,
rolled back. 40 originals per target table (dsb, tpch, tpcds; seed 1), with an added column of each
type from INT through NVARCHAR(4000) and NVARCHAR(MAX), and with NVARCHAR(MAX) plus the 0.5% hint.
Records parallelism and the largest AvgRowSize of the scan/filter operators.
  python3 experiments/optimizer_probes/39b_lob_width_sweep.py      # writes lob_width_sweep.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import importlib.util, re, random, collections, json, sys
spec = importlib.util.spec_from_file_location("p39", _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "39_lob_column_added.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
HINT = " OPTION (USE HINT('ASSUME_FIXED_MIN_SELECTIVITY_FOR_REGEXP'))"
def plan_rs(cur, sql):
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); docs = []
        while True:
            if cur.description: docs += [str(r[0]) for r in cur.fetchall() if r and r[0]]
            if not cur.nextset(): break
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    x = next(d for d in docs if 'StatementType="SELECT"' in d)
    scan = [t for t in re.findall(r'<RelOp [^>]*>', x) if re.search(r'PhysicalOp="(Table Scan|Clustered Index Scan|Index Scan|Index Seek|Filter)"', t)]
    rs = max(float(re.search(r'AvgRowSize="([\d.]+)"', t)[1]) for t in scan) if scan else None
    return bool(re.search(r'<RelOp [^>]*Parallel="(?:true|1)"', x)), rs
STATES = [("base", None), ("int", "INT NULL")] + [(f"nv{n}", f"NVARCHAR({n}) NULL") for n in (25, 50, 100, 200, 400, 800, 1600, 4000)] + [("max", "NVARCHAR(MAX) NULL"), ("max+0.5%hint", "NVARCHAR(MAX) NULL")]
out = {}
for ds, db in (("dsb", "dsb_10gb"), ("tpch", "tpch_10gb"), ("tpcds", "tpc_ds_10gb")):
    qs = m.load(ds); random.Random(1).shuffle(qs)
    by = collections.defaultdict(list)
    for q in qs: by[q["table"]].append(q)
    sample = [q for t in by for q in by[t][:40] if len(by[t]) >= 40]
    con, cur = m.M.connect(db); tables = sorted({q["table"] for q in sample})
    for st, typ in STATES:
        if typ: cur.execute("BEGIN TRAN"); [cur.execute(f"ALTER TABLE [{t}] ADD [lob_probe] {typ}") for t in tables]
        try:
            for q in sample:
                s, _ = m.stmt(cur, q["table"], q["orig"])
                if st.endswith("hint"): s = s.rstrip(";") + HINT + ";"
                out[(ds, q["table"], st, q["qid"])] = plan_rs(cur, s)
        finally:
            cur.execute("IF @@TRANCOUNT > 0 ROLLBACK TRAN")
    cur.execute("SELECT COUNT(*) FROM sys.columns WHERE name='lob_probe'"); assert cur.fetchone()[0] == 0
    con.close()
    for t in tables:
        row = []
        for st, _ in STATES:
            v = [out[k] for k in out if k[0] == ds and k[1] == t and k[2] == st]
            row.append(f"{st}:{sum(p for p, _ in v)}/{len(v)} rs={v[0][1]:.0f}")
        print(f"{ds}.{t}: " + "  ".join(row), flush=True)
json.dump({"|".join(k): v for k, v in out.items()}, open(_loc("sqlserver/optimizer_probes", "lob_width_sweep.json"), "w"))
