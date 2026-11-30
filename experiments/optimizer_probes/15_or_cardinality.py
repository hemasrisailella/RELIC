"""How does SQL Server estimate the cardinality of an OR of LIKEs? (S4.1, "Disjunctions")

On tpch orders.o_comment (15M rows), compile-only (SET SHOWPLAN_XML ON):
  * each arm alone (common words, an absent substring);
  * ORs built up one arm at a time from the same words, so each OR contains the previous;
and compare the estimate with two combination rules: the plain sum of the arms, and
independence 1 - prod(1 - p_i).
Writes mssql_or_cardinality.json next to this script.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
import os, re, json, pyodbc
HERE = os.path.dirname(os.path.abspath(__file__))
cn = pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'),
                    timeout=30)
cn.timeout = 300; cur = cn.cursor()
N = 15_000_000


def est(where):
    cur.execute("SET SHOWPLAN_XML ON"); cur.execute(f"SELECT * FROM orders WHERE {where}")
    x = cur.fetchone()[0]
    while cur.nextset():
        try: x = cur.fetchone()[0]
        except Exception: pass
    cur.execute("SET SHOWPLAN_XML OFF")
    return float(re.search(r'StatementEstRows="([\d.eE+-]+)"', x).group(1)) / N


WORDS = ["quickly", "slyly", "furiously", "carefully", "blithely", "ironic"]
arm = {w: est(f"o_comment LIKE '%{w}%'") for w in WORDS}
absent = est("o_comment LIKE '%zzzzzzzznotfound%'")
print("single arms:", {w: f"{100*p:.2f}%" for w, p in arm.items()}, f"| absent substring {100*absent:.4f}%")
rows = []
print(f"\n{'OR of':<40} {'estimate':>9} {'sum of arms':>12} {'independence':>13}")
for k in range(1, len(WORDS) + 1):
    ws = WORDS[:k]
    e = est(" OR ".join(f"o_comment LIKE '%{w}%'" for w in ws))
    s = sum(arm[w] for w in ws); ind = 1.0
    for w in ws: ind *= (1 - arm[w])
    ind = 1 - ind
    rows.append(dict(arms=ws, estimate=e, sum=s, independence=ind))
    print(f"{' | '.join(ws):<40} {100*e:8.2f}% {100*s:11.2f}% {100*ind:12.2f}%")
# the inversion probe's conjuncts (04_stage2_inversion.py)
pref = est("o_comment LIKE '%aa%' OR o_comment LIKE '%bb%' OR o_comment LIKE '%cc%' OR o_comment LIKE '%dd%'")
resid = est("REGEXP_LIKE(o_comment,'aa.bb')")
print(f"\nprobe 04: prefilter aa|bb|cc|dd {100*pref:.2f}%   residual regexp 'aa.bb' {100*resid:.2f}%")
json.dump(dict(arm=arm, absent=absent, ors=rows, probe04_prefilter=pref, probe04_residual=resid),
          open(_loc(_OLD_HERE, "mssql_or_cardinality.json"), "w"), indent=1)
