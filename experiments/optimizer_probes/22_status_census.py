#!/usr/bin/env python3
"""Deployed complete/partial split per dataset, using each column's REAL newline fact.

Pattern-level counts are column-agnostic, but on SQL Server the split depends on the target
column: RE2's '.' excludes newline while LIKE's '_' does not, so a pattern containing '.'
is exactly translatable on a column with no newlines and only a prefilter on one with them.
This records, per dataset and column, the newline fact and the resulting Stage 1 status.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json, collections
HERE = os.path.dirname(os.path.abspath(__file__))
SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from harness_statements import column_has_newline
from tsql_compat import unsupported_reason
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter

DATASETS = ["bird", "dblp", "dsb", "enron", "imdb", "prosite", "tpcds", "tpch", "us_acc", "webpages"]
out, cols = [], {}
s1 = Stage1Converter(min_len=1, engine="sqlserver")
for ds in DATASETS:
    rows = list(csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8")))
    con, cur = M.connect(rows[0]["db"])
    c = collections.Counter()
    for r in rows:
        if unsupported_reason(r["inst_regex"]):
            c["re2-unsupported"] += 1; continue
        k = (r["table"], r["column"])
        if k not in cols:
            cols[k] = column_has_newline(cur, *k)
            print(f"  {ds}: {k[0]}.{k[1]} newline={cols[k]}", flush=True)
        tok = _rt.set_column_newline(cols[k])
        try: o = s1.convert(f"select * from {k[0]} where regexp_like({k[1]},'{r['inst_regex']}')")
        except Exception: c["error"] += 1; continue
        finally: _rt._COL_NEWLINE.reset(tok)
        c[o.status] += 1
    con.close()
    out.append(dict(ds=ds, **c))
    print(f"{ds}: complete {c['complete']}  partial {c['partial']}  impossible {c['impossible']}", flush=True)

json.dump(dict(columns={f"{t}.{c_}": v for (t, c_), v in cols.items()}, per_dataset=out),
          open(_loc(_OLD_HERE, "mssql_status_census.json"), "w"), indent=1)
tot = collections.Counter()
for r in out:
    for k, v in r.items():
        if k != "ds": tot[k] += v
n = sum(tot.values())
print(f"\n==== deployed over {n:,} queries (1,000 patterns x 10 datasets) ====")
for k in ("complete", "partial", "impossible", "re2-unsupported", "error"):
    if tot[k]: print(f"   {k:16} {tot[k]:6,}  ({100*tot[k]/n:.1f}%)")
nl = sum(1 for v in cols.values() if v)
print(f"\ncolumns containing a newline: {nl}/{len(cols)}")
for k, v in sorted(cols.items()): print(f"   {k[0]+'.'+k[1]:40} {'HAS newlines' if v else 'none'}")
