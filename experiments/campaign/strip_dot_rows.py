#!/usr/bin/env python3
"""Remove the rows whose Stage 1 output changes under the newline fix, so the resumable
harness re-measures them.

SQL Server's regex is RE2-based: '.' excludes '\n', while LIKE's '_'/'%' match it. Any
pattern containing '.' over a column that contains a newline was therefore translated to a
LIKE form that accepts strings the regex rejects -- 574 of 19,922 runs returned a superset.
regex_translator now declines the exact form for those, routing them to the prefilter.
Only bird / enron / webpages have newline-bearing columns (33%, 94%, 99% of rows); the
other seven datasets are untouched.

Stripped rows are copied to results_v3_dotfix_backup/ first.

  python3 experiments/campaign/strip_dot_rows.py [--apply]      (default: dry run)
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_BAK = "sqlserver/results_v3_dotfix_backup"  # where BAK pointed in the working tree
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_RES = "sqlserver/results_v3"  # where RES pointed in the working tree
import csv, os, re, sys, shutil
csv.field_size_limit(2 ** 31 - 1)
HERE = os.path.dirname(os.path.abspath(__file__))
RES = _layout.virtual(_OLD_RES)
BAK = _layout.virtual(_OLD_BAK)
NEWLINE_DS = {"bird", "enron", "webpages"}
DOT = re.compile(r"(?<!\\)\.")
PAT = re.compile(r"regexp_like\s*\([^,]+,\s*'((?:[^']|'')*)'\s*\)", re.I | re.S)
apply_ = "--apply" in sys.argv

total_keep = total_drop = 0
for fn in sorted(os.listdir(RES)):
    if not fn.endswith(".csv"):
        continue
    ds = fn.replace("_windex.csv", "").replace("_woindex.csv", "")
    rows = list(csv.DictReader(open(_loc(_OLD_RES, fn), encoding="utf-8", errors="replace")))
    if ds not in NEWLINE_DS or not rows:
        total_keep += len(rows); continue
    keep, drop = [], []
    for r in rows:
        m = PAT.search(r.get("orig_query") or "")
        (drop if (m and DOT.search(m.group(1))) else keep).append(r)
    print("%-24s keep %4d  strip %4d" % (fn, len(keep), len(drop)))
    total_keep += len(keep); total_drop += len(drop)
    if apply_ and drop:
        os.makedirs(BAK, exist_ok=True)
        if not os.path.exists(_loc(_OLD_BAK, fn)):
            shutil.copy2(_loc(_OLD_RES, fn), _loc(_OLD_BAK, fn))
        w = csv.DictWriter(open(_loc(_OLD_RES, fn), "w", newline="", encoding="utf-8"),
                           fieldnames=list(rows[0].keys()), extrasaction="ignore")
        w.writeheader(); w.writerows(keep)
print("\nTOTAL keep %d  strip %d" % (total_keep, total_drop))
print("DRY RUN -- nothing written. Re-run with --apply to strip." if not apply_
      else "Stripped. Backup in %s" % BAK)
