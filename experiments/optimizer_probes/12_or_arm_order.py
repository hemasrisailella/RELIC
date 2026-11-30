"""Does SQL Server reorder the arms of an OR?

Stage 2 writes the arms of an OR group most-matching first, so that the disjunction
short-circuits early. That only matters if the optimizer keeps the written order. Probe 03
shows it DOES reorder AND conjuncts; this asks the same of OR arms. Each query writes arms
of very different estimated selectivity (a common substring, a rare one, one in between) in
opposite orders, and reads back the order of the arms in the plan's predicate.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc, json, os, xml.etree.ElementTree as ET, re
NS = '{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
cn = pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'),
                    timeout=30)
cn.timeout = 300; cur = cn.cursor()


def arms(sql):
    cur.execute("SET SHOWPLAN_XML ON"); cur.execute(sql); x = cur.fetchone()[0]
    while cur.nextset():
        try: x = cur.fetchone()[0]
        except Exception: pass
    cur.execute("SET SHOWPLAN_XML OFF")
    r = ET.fromstring(x)
    for pr in r.iter(f'{NS}Predicate'):
        so = pr.find(f'.//{NS}ScalarOperator')
        if so is not None and 'like' in (so.get('ScalarString') or '').lower():
            return re.findall(r"like N'([^']*)'", so.get('ScalarString'))
    return []


def est(sub):
    cur.execute("SET SHOWPLAN_XML ON")
    cur.execute(f"SELECT * FROM orders WHERE o_comment LIKE '{sub}'"); x = cur.fetchone()[0]
    cur.execute("SET SHOWPLAN_XML OFF")
    m = re.search(r'StatementEstRows="([\d.eE+-]+)"', x)
    return float(m.group(1)) if m else float('nan')


ARMS = ['%the%', '%furious%', '%zzzzq%']          # common, in between, rare
EST = {a: est(a) for a in ARMS}
print("estimated rows per arm alone:", {a: f"{v:,.0f}" for a, v in EST.items()})
OUT = {"est": EST, "cases": {}}
cases = {"common first": ARMS, "rare first": ARMS[::-1], "middle first": [ARMS[1], ARMS[2], ARMS[0]]}
kept = 0
for name, order in cases.items():
    sql = "SELECT * FROM orders WHERE " + " OR ".join(f"o_comment LIKE '{a}'" for a in order)
    got = arms(sql)
    same = got == order
    kept += same
    OUT["cases"][name] = dict(written=order, plan=got, kept=same)
    print(f"{name:<13} written {order}  ->  plan {got}   {'KEPT' if same else 'REORDERED'}")
print(f"\nwritten OR-arm order kept in {kept}/{len(cases)} cases")
OUT["kept"] = kept; OUT["n"] = len(cases)
json.dump(OUT, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mssql_or_arm_order.json"), "w"), indent=1)
