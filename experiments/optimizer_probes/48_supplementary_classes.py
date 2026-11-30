#!/usr/bin/env python3
"""Do Stage 1's rewrites of Unicode classes, dots and negated classes keep rows whose matching character is outside the BMP? Rows with one
supplementary member of each class, in a temporary table under the workload's collation; the original
REGEXP_LIKE against Stage 1's exact output, as measured (BMP-only) and with the column declared to hold
supplementary characters (Stage1Converter(supplementary=...)). Nothing touches the data.
  python3 experiments/optimizer_probes/48_supplementary_classes.py   -> optimizer_probes/supplementary_classes.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, json
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
import harness as M
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
CONV = {"BMP-only (as measured)": Stage1Converter(min_len=1, engine="sqlserver"),
        "supplementary flag on": Stage1Converter(min_len=1, engine="sqlserver", supplementary={("t", "c")})}
_rt.set_column_newline(True); _rt._ENGINE.set("sqlserver")
ROWS = [("x\U0001D400y", "U+1D400 MATHEMATICAL BOLD CAPITAL A (L)"), ("x\U0001D7CEy", "U+1D7CE MATHEMATICAL BOLD DIGIT ZERO (Nd)"),
        ("x\U0001F600y", "U+1F600 GRINNING FACE (So)"), ("xAy", "A (L)"), ("x5y", "5 (Nd)"), ("x©y", "U+00A9 COPYRIGHT SIGN (So)"), ("xy", "none")]
PATS = ["x\\p{L}y", "x\\p{Nd}y", "x\\p{So}y", "\\p{So}", "x\\P{L}y", "x[^a-z]y", "x.y", "x..y", "x[^a-z]{2}y", "x[0-9]y"]
con, cur = M.connect("enron")
cur.execute("IF OBJECT_ID('tempdb..#t') IS NOT NULL DROP TABLE #t")
cur.execute("CREATE TABLE #t (id int, c NVARCHAR(20) COLLATE Latin1_General_100_BIN2)")
for i, (v, _) in enumerate(ROWS): cur.execute("INSERT INTO #t VALUES (?, ?)", i, v)
out = []
for mode, s1 in CONV.items():
  print("==", mode)
  for p in PATS:
    c = s1.convert(f"select * from t where regexp_like(c,N'{p}')")
    rw = c.naive_query.split(" where ", 1)[1] if c.naive_query else None
    cur.execute(f"SELECT id FROM #t WHERE REGEXP_LIKE(c, N'{p}') ORDER BY id"); orig = [r[0] for r in cur.fetchall()]
    got = None
    if rw:
        cur.execute(f"SELECT id FROM #t WHERE {rw} ORDER BY id"); got = [r[0] for r in cur.fetchall()]
    lost = [ROWS[i][1] for i in orig if got is not None and i not in got]; extra = [ROWS[i][1] for i in (got or []) if i not in orig]
    out.append(dict(mode=mode, pattern=p, status=c.status, rewrite_chars=len(rw or ""), original=[ROWS[i][1] for i in orig], lost=lost, extra=extra))
    print(f"   {p:12} {c.status:10} lost {len(lost)}  extra {len(extra)}")
json.dump(out, open(_loc(_OLD_HERE, "supplementary_classes.json"), "w"), indent=1, ensure_ascii=False)
