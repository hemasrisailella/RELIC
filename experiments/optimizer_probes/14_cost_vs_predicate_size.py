"""Controlled version of probe 13 for Section 4.1: does the estimated CPU cost of a predicate
grow with the predicate?

One table (tpch orders, 15M rows), one column (o_comment). Regexes of increasing length and
OR lists of 1..1024 LIKEs (every width 1-10 around the scan/Filter boundary), each compiled with SET SHOWPLAN_XML ON (nothing executes). For the
operator that evaluates the predicate -- the scan itself, or a separate Filter -- reports
where it sits and its estimated CPU per input row (x DOP when parallel).
Writes mssql_cost_vs_size.json next to this script.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
import os, re, json, pyodbc, xml.etree.ElementTree as ET
NS = '{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
HERE = os.path.dirname(os.path.abspath(__file__))
cn = pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'),
                    timeout=30)
cn.timeout = 600; cur = cn.cursor()


def plan(where):
    cur.execute("SET SHOWPLAN_XML ON")
    cur.execute(f"SELECT * FROM orders WHERE {where}"); x = cur.fetchone()[0]
    while cur.nextset():
        try: x = cur.fetchone()[0]
        except Exception: pass
    cur.execute("SET SHOWPLAN_XML OFF")
    return ET.fromstring(x)


def site(root):
    hw = root.find(f".//{NS}OptimizerHardwareDependentProperties")
    dop = float(hw.get("EstimatedAvailableDegreeOfParallelism") or 1)
    for rel in root.iter(f"{NS}RelOp"):
        op = rel.get("PhysicalOp")
        own = [c for c in rel if c.tag != f"{NS}RelOp"]
        txt = ""
        for c in own:
            for pr in c.findall(f"{NS}Predicate"):
                so = pr.find(f".//{NS}ScalarOperator"); txt = so.get("ScalarString") if so is not None else ""
        if not txt or not re.search(r"like|regexp", txt, re.I):
            continue
        if op == "Filter":
            kid = next(c for c in rel.iter(f"{NS}RelOp") if c is not rel)
            rows = float(kid.get("EstimateRows"))
        else:
            rows = float(rel.get("EstimatedRowsRead") or rel.get("TableCardinality"))
        par = rel.get("Parallel") == "1"
        return op, float(rel.get("EstimateCPU")) * (dop if par else 1) / rows, float(rel.get("EstimateCPU"))
    return None, None, None


cases = [("regex, 2 chars", "REGEXP_LIKE(o_comment, 'ab')"),
         ("regex, 7 chars", "REGEXP_LIKE(o_comment, 'quick.y')"),
         ("regex, 29 chars", "REGEXP_LIKE(o_comment, '(furious|quick|silent)ly.*de')"),
         ("regex, 63 chars", "REGEXP_LIKE(o_comment, '(furious|quick|silent|blithe|ironic|final|even|bold)ly [a-z]+s')")]
for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 16, 32, 64, 128, 256, 512, 1024):
    cases.append((f"OR of {n} LIKE", " OR ".join(f"o_comment LIKE '%q{i:04d}z%'" for i in range(n))))
out = []
print(f"{'predicate':<20} {'evaluated in':<16} {'per-row CPU':>14}")
for name, w in cases:
    op, pr, raw = site(plan(w))
    out.append(dict(predicate=name, operator=op, per_row=pr, estimate_cpu=raw))
    print(f"{name:<20} {op or '?':<16} {pr:14.3e}  EstimateCPU {raw:.5f}" if pr else f"{name:<20} {'?':<16}")
json.dump(out, open(_loc(_OLD_HERE, "mssql_cost_vs_size.json"), "w"), indent=1)
