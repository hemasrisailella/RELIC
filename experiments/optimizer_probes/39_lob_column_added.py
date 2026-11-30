#!/usr/bin/env python3
"""Converse of probe 30: does ADDING a large-object column to a table whose REGEXP plans are
parallel make them serial? Compile-only (SHOWPLAN_XML), schema change rolled back.

The paper says the originals are parallel on every query of dsb, tpcds and tpch -- the only
datasets whose tables have no NVARCHAR(MAX) column -- and serial on every query elsewhere,
because the campaign's statement returns every column (SELECT * as variable assignment) and a
large-object column in the output keeps a REGEXP_LIKE plan serial. Probe 30 removed the column
on serial datasets; this probe adds one on the parallel ones.

For every campaign query of dsb, tpcds and tpch, the original and its deployed rewrite are
compiled in the campaign's form (DECLARE one variable per column; SELECT @c0=[col0], ... FROM
<the stored FROM/WHERE>), each time reading the table's CURRENT column list, in these states:
  base       the table as it is (must reproduce the campaign's parallel plans)
  max_null   + one NVARCHAR(MAX) NULL column on every target table of the dataset
  w4000      + one NVARCHAR(4000) NULL column instead (wide but not a large object: a control)
  max_full   dsb only: + NVARCHAR(MAX) filled with the target column's values
Every added column lives inside BEGIN TRAN ... ROLLBACK on this connection, so the benchmark
tables are left exactly as they were. Parallel = some RelOp of the plan has Parallel="true".

  python3 experiments/optimizer_probes/39_lob_column_added.py            # writes lob_column_added.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json, re, html, time, collections
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE)
pass
csv.field_size_limit(sys.maxsize)
import harness as M

RES = _loc(_OLD_SS, "campaign_final")
DB = {"dsb": "dsb_10gb", "tpcds": "tpc_ds_10gb", "tpch": "tpch_10gb"}
COL = "lob_probe"
ST = re.compile(r'StatementText="([^"]*)"')


def coltypes(cur, tbl):
    cur.execute("""SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, NUMERIC_SCALE
                   FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME=? ORDER BY ORDINAL_POSITION""", tbl)
    out = []
    for name, dt, clen, prec, scale in cur.fetchall():
        if clen is not None:
            t = f"{dt}({'max' if clen == -1 else clen})"
        elif dt in ("decimal", "numeric"):
            t = f"{dt}({prec},{scale})"
        else:
            t = dt
        out.append((name, t))
    return out


def stmt(cur, tbl, from_clause):
    cols = coltypes(cur, tbl)
    decl = ", ".join(f"@c{i} {t}" for i, (_, t) in enumerate(cols))
    asg = ", ".join(f"@c{i}=[{n}]" for i, (n, _) in enumerate(cols))
    return f"DECLARE {decl}; SELECT {asg} {from_clause};", len(cols)


def plan(cur, sql):
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); docs = []
        while True:
            if cur.description:
                docs += [str(r[0]) for r in cur.fetchall() if r and r[0]]
            if not cur.nextset():
                break
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    x = next(d for d in docs if 'StatementType="SELECT"' in d)
    npr = re.search(r'NonParallelPlanReason="(\w+)"', x)
    return dict(par=bool(re.search(r'<RelOp [^>]*Parallel="(?:true|1)"', x)), npr=npr[1] if npr else None,
                cost=float(re.search(r'StatementSubTreeCost="([\d.eE+-]+)"', x)[1]))


def load(ds):
    meta = {r["qid"]: r for r in csv.DictReader(open(os.path.join(RES, f"{ds}.csv"), encoding="utf-8"))}
    qs = []
    for line in open(os.path.join(RES, "plans", f"{ds}_windex.jsonl"), encoding="utf-8"):
        d = json.loads(line); p = d["plans"]; r = meta[d["qid"]]
        if "orig_free" not in p or "rw_free" not in p:
            continue
        f = {}
        for k in ("orig_free", "rw_free"):
            s = html.unescape(ST.search(p[k])[1]); f[k] = s[s.upper().index(" FROM ") + 1:].rstrip().rstrip(";")
        qs.append(dict(qid=d["qid"], table=r["table"], column=r["column"], status=r["status"],
                       campaign_par=r["orig_free_par"] == "True", orig=f["orig_free"], rw=f["rw_free"]))
    return qs


def compile_all(cur, qs, state, out):
    for q in qs:
        for arm in ("orig", "rw"):
            s, ncol = stmt(cur, q["table"], q[arm])
            try:
                out[(q["qid"], arm, state)] = dict(plan(cur, s), ncol=ncol)
            except Exception as e:
                out[(q["qid"], arm, state)] = dict(error=str(e)[:200])


def main():
    res, t0 = {}, time.time()
    for ds, db in DB.items():
        qs = load(ds); tables = sorted({q["table"] for q in qs})
        con, cur = M.connect(db)
        compile_all(cur, qs, "base", res)
        states = [("max_null", "NVARCHAR(MAX) NULL", False), ("w4000", "NVARCHAR(4000) NULL", False)]
        if ds == "dsb":
            states.append(("max_full", "NVARCHAR(MAX) NULL", True))
        for state, typ, fill in states:
            cur.execute("BEGIN TRAN")
            try:
                for t in tables:
                    cur.execute(f"ALTER TABLE [{t}] ADD [{COL}] {typ}")
                if fill:
                    tgt = {q["table"]: q["column"] for q in qs}
                    for t in tables:
                        cur.execute(f"UPDATE [{t}] SET [{COL}] = CAST([{tgt[t]}] AS NVARCHAR(MAX))")
                compile_all(cur, qs, state, res)
            finally:
                cur.execute("IF @@TRANCOUNT > 0 ROLLBACK TRAN")
            cur.execute("SELECT COUNT(*) FROM sys.columns WHERE name=?", COL)
            assert cur.fetchone()[0] == 0, "probe column still present after rollback"
        con.close()
        print(f"{ds}: {len(qs)} queries, {time.time() - t0:.0f}s", flush=True)
        res_ds = {k: v for k, v in res.items()}
    # summary
    summ = {}
    for ds in DB:
        qs = load(ds)
        for state in ("base", "max_null", "w4000", "max_full"):
            for arm in ("orig", "rw"):
                v = [res.get((q["qid"], arm, state)) for q in qs]
                v = [x for x in v if x is not None]
                if not v:
                    continue
                ok = [x for x in v if "error" not in x]
                summ[f"{ds}/{state}/{arm}"] = dict(n=len(v), errors=len(v) - len(ok), parallel=sum(x["par"] for x in ok),
                                                   npr=dict(collections.Counter(x["npr"] for x in ok if not x["par"])))
        summ[f"{ds}/campaign_parallel"] = sum(q["campaign_par"] for q in qs)
    for k, v in summ.items():
        print(f"  {k:28} {v}")
    json.dump(dict(summary=summ, per_query=[dict(qid=k[0], arm=k[1], state=k[2], **v) for k, v in res.items()]),
              open(_loc(_OLD_HERE, "lob_column_added.json"), "w"), indent=0)


if __name__ == "__main__":
    main()
