#!/usr/bin/env python3
"""Unicode classes as SQL Server reads them. For every RE2 Unicode group name
(re2_unicode_names.txt, parsed from RE2's unicode_groups.cc), ask REGEXP_LIKE which BMP
characters '^\\p{Name}$' accepts, over a table of every non-surrogate BMP character, and
write the sets as code-point intervals to src/relic/unicode_classes.json. The converter
reads \\pN, \\p{Name}, \\PN and \\P{Name} from that file and declines them without it, so the
sets are the engine's own whatever Unicode version Python has. A name the engine rejects is
left out (and stays declined). Checks: every row is one character to the engine; \\P{Name}
is the complement of \\p{Name}; the one-letter spelling \\pL equals \\p{L}. VALUES only.

  python3 experiments/setup/build_unicode_classes.py      ->  src/relic/unicode_classes.json, unicode_classes_meta.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, json, pyodbc
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
CS = (('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=master'))
NAMES = [l.strip() for l in open(_loc(_OLD_HERE, "re2_unicode_names.txt")) if l.strip()]
cur = pyodbc.connect(CS, autocommit=True).cursor()
cur.execute("IF OBJECT_ID('tempdb..#b') IS NOT NULL DROP TABLE #b")
cur.execute("CREATE TABLE #b (i INT PRIMARY KEY, c NVARCHAR(2) COLLATE Latin1_General_100_BIN2)")
cur.execute(""";WITH t AS (SELECT TOP (65536) ROW_NUMBER() OVER (ORDER BY (SELECT NULL)) - 1 AS n
                FROM sys.all_objects a CROSS JOIN sys.all_objects b)
               INSERT INTO #b SELECT n, NCHAR(n) FROM t WHERE n < 55296 OR n > 57343""")
U = cur.execute("SELECT COUNT(*) FROM #b").fetchone()[0]
one = cur.execute("SELECT COUNT(*) FROM #b WHERE REGEXP_LIKE(c, N'^.$', 's')").fetchone()[0]
assert U == 63488 and one == U, (U, one)


def hits(rx):
    return [r[0] for r in cur.execute("SELECT i FROM #b WHERE REGEXP_LIKE(c, ?) ORDER BY i", rx).fetchall()]


def intervals(cps):
    out = []
    for c in cps:
        if out and c == out[-1][1] + 1:
            out[-1][1] = c
        else:
            out.append([c, c])
    return out


table, meta = {}, dict(universe=U, rejected={}, complement_mismatch=[], one_letter_mismatch=[], sizes={})
for n, name in enumerate(NAMES, 1):
    try:
        pos = hits("^\\p{%s}$" % name)
        neg = hits("^\\P{%s}$" % name)
    except pyodbc.Error as e:
        meta["rejected"][name] = str(e).split("]")[-1][:160]; continue
    if len(pos) + len(neg) != U or set(pos) & set(neg):
        meta["complement_mismatch"].append(name); continue
    if len(name) == 1 and hits("^\\p%s$" % name) != pos:
        meta["one_letter_mismatch"].append(name); continue
    table[name] = intervals(pos); meta["sizes"][name] = len(pos)
    if n % 20 == 0:
        print(f"  {n}/{len(NAMES)} names, {len(table)} kept, {len(meta['rejected'])} rejected", flush=True)
json.dump(table, open(_loc(_OLD_PROJ, "RELIC", "relic", "unicode_classes.json"), "w"))
json.dump(meta, open(_loc(_OLD_HERE, "unicode_classes_meta.json"), "w"), indent=1)
print(f"{len(table)} classes written; {len(meta['rejected'])} names rejected by the engine; "
      f"{len(meta['complement_mismatch'])} complement and {len(meta['one_letter_mismatch'])} one-letter mismatches")
