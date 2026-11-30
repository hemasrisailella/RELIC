#!/usr/bin/env python3
"""The LIKE counterpart of probe 35(a): for each regex pattern of that probe, the equivalent
LIKE on tpch orders.o_comment, its estimate (SHOWPLAN_XML) against its true match fraction
(COUNT). Reads estimate_vs_match.json for the regex side; writes like_estimate_vs_match.json.
  python3 experiments/optimizer_probes/36_like_estimate_vs_match.py"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
import os, re, json, pyodbc
HERE = os.path.dirname(os.path.abspath(__file__))
c = pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=tpch_10gb'), autocommit=True).cursor()
c.connection.timeout = 1800
# regex -> exactly equivalent LIKE (o_comment has no newline and no LIKE metacharacters in these spans)
LIKE = {".": "_%", "e": "%e%", "^[a-s]": "[a-s]%", "s ": "%s %", "^[a-l]": "[a-l]%", "ly": "%ly%",
        "^[a-f]": "[a-f]%", "the": "%the%", "^[a-c]": "[a-c]%", "slyly": "%slyly%", "quickly": "%quickly%",
        "furious": "%furious%", "^b": "b%", "pending": "%pending%", "ironic": "%ironic%", "x": "%x%",
        "q": "%q%", "deposits.*requests": "%deposits%requests%", "^quickly": "quickly%",
        "zzzzzzzznotfound": "%zzzzzzzznotfound%"}
nl = c.execute("SELECT COUNT_BIG(*) FROM orders WHERE CHARINDEX(NCHAR(10), o_comment) > 0").fetchone()[0]
rx = {x["pattern"]: x for x in json.load(open(_loc(_OLD_HERE, "estimate_vs_match.json")))["orders"]["patterns"]}
N = c.execute("SELECT COUNT_BIG(*) FROM orders").fetchone()[0]


def est(sql):
    c.execute("SET SHOWPLAN_XML ON"); c.execute(sql); x = c.fetchone()[0]
    while c.nextset():
        pass
    c.execute("SET SHOWPLAN_XML OFF")
    return float(re.search(r'StatementEstRows="([\d.eE+-]+)"', x).group(1))


rows = []
for p, l in LIKE.items():
    e = est(f"SELECT * FROM orders WHERE o_comment LIKE N'{l}'")
    m = c.execute(f"SELECT COUNT_BIG(*) FROM orders WHERE o_comment LIKE N'{l}'").fetchone()[0]
    assert m == rx[p]["matches"], (p, l, m, rx[p]["matches"])   # same rows as the regex
    qe = max(e, 1) / max(m, 1); qe = max(qe, 1 / qe)
    rows.append(dict(regex=p, like=l, true_pct=100 * m / N, like_est_pct=100 * e / N, regex_est_pct=rx[p]["est_pct"],
                     like_qerror=qe, regex_qerror=max(max(rx[p]["est_rows"], 1) / max(m, 1), max(m, 1) / max(rx[p]["est_rows"], 1))))
    r = rows[-1]
    print(f"  {l:22} true {r['true_pct']:7.3f}%   LIKE est {r['like_est_pct']:7.3f}%  (q {qe:8.2f})   REGEXP est 9.000% (q {r['regex_qerror']:9.1f})", flush=True)
json.dump(dict(rows=N, newline_rows=nl, patterns=rows), open(_loc(_OLD_HERE, "like_estimate_vs_match.json"), "w"), indent=1)
print("rows containing a newline:", nl)
