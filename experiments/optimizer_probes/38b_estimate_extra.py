#!/usr/bin/env python3
"""The extra row of the paper's estimate table (tab:ninepct): one PROSITE pattern of our own, not a
workload query, chosen to match about 70% of the sequences while its complete LIKE rewrite is
estimated near 30% -- the REGEXP estimate stays at 9% regardless.

How it was chosen (2026-11-28): two-letter motifs, classes of two residues and two-way
alternations were shortlisted on the column's cached 5,000-value sample for a sampled match share
near 70%, their Stage 1 rewrites compiled, and [RK]F|MP picked ([RK]: the basic residues, a class
PROSITE motifs use) among those within a point of 70% / 30%.

This script recomputes the row: Stage 1's rewrite, the exact row count of both forms (they must
agree), and both estimates from SET SHOWPLAN_XML of the statements as the campaign submits them
(build_assign_any + nprefix). The estimates come from the statistics in place at run time; the
statistics object on the column is recorded with the row (rows sampled, last update).
  python3 experiments/optimizer_probes/38b_estimate_extra.py   -> optimizer_probes/estimate_extra.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, json, time
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
import harness as M, run_campaign as RC
from harness_statements import build_assign_any
from tsql_compat import nprefix
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
import xml.etree.ElementTree as ET
NS = "{http://schemas.microsoft.com/sqlserver/2004/07/showplan}"
DS, DB, TBL, COL, PAT = "prosite", "prosite", "protein_seq", "sequence", "[RK]F|MP"


def est(cur, sql):
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); docs = []
        while True:
            if cur.description: docs += [str(r[0]) for r in cur.fetchall() if r and r[0]]
            if not cur.nextset(): break
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    return float(ET.fromstring(next(d for d in docs if 'StatementType="SELECT"' in d)).find(f".//{NS}StmtSimple").get("StatementEstRows"))


con, cur = M.connect(DB); types = M.get_coltypes(cur, TBL); force = DS not in RC.INDEXED
s1 = Stage1Converter(min_len=1, engine="sqlserver"); _rt.set_column_newline(True); _rt._ENGINE.set("sqlserver")
oq = f"select * from {TBL} where regexp_like({COL},N'{PAT}')"
c = s1.convert(oq); _rt._ENGINE.set("sqlserver"); rw = c.naive_query
assert c.status == "complete", c.status
cur.execute(f"select count(*) from {TBL}"); n = cur.fetchone()[0]
cur.execute(f"select count(*) from {TBL} where regexp_like({COL}, N'{PAT}')"); act = cur.fetchone()[0]
cur.execute(f"select count(*) from {TBL} where " + rw.split(" where ", 1)[1]); act_rw = cur.fetchone()[0]
assert act == act_rw, (act, act_rw)
so, sw = nprefix(build_assign_any(oq, TBL, types, force)), nprefix(build_assign_any(rw, TBL, types, force))
e_rx, e_lk = est(cur, so), est(cur, sw)
cur.execute("""select s.name, sp.rows, sp.rows_sampled, convert(varchar(19), sp.last_updated, 120)
               from sys.stats s join sys.stats_columns sc on sc.object_id = s.object_id and sc.stats_id = s.stats_id and sc.stats_column_id = 1
               join sys.columns cl on cl.object_id = s.object_id and cl.column_id = sc.column_id
               cross apply sys.dm_db_stats_properties(s.object_id, s.stats_id) sp
               where s.object_id = object_id(?) and cl.name = ?""", TBL, COL)
stats = [dict(name=r[0], rows=int(r[1]), rows_sampled=int(r[2]), last_updated=r[3]) for r in cur.fetchall()]
con.close()
row = dict(qid="extra_prosite_RKF_MP", dataset=DS, table=TBL, column=COL, pattern=PAT, rows=n, actual=act,
           regex_est=e_rx, like_est=e_lk, regex_disp=round(e_rx), like_disp=round(e_lk), rewrite=rw,
           orig_stmt=so, rw_stmt=sw, stats_at_compile=stats, compiled=time.strftime("%F %T"))
json.dump(dict(note="not a workload query; estimates from the statistics recorded in stats_at_compile", row=row),
          open(_loc(_OLD_HERE, "estimate_extra.json"), "w"), indent=1)
print(f"{PAT}: {c.status}, rewrite {rw.split(' where ', 1)[1]}\n  rows {n:,}  actual {act:,} ({100 * act / n:.1f}%)  "
      f"REGEXP est {e_rx:,.0f} ({100 * e_rx / n:.1f}%)  LIKE est {e_lk:,.0f} ({100 * e_lk / n:.1f}%)  stats {stats}")
