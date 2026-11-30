#!/usr/bin/env python3
"""T-SQL compatibility layer for the SQL Server runs.

Two things PostgreSQL does not need and SQL Server does. Both were found by auditing the
v2 SQL Server corpus (20,000 rows), where they accounted for every one of the 132 errors
AND for 144 rows that reported status=ok while measuring the wrong query.

1. UNICODE STRING LITERALS.  The server collation is SQL_Latin1_General_CP1_CI_AS, a
   non-Unicode codepage, so an unprefixed literal is narrowed on the way in and every
   character outside the codepage becomes '?'.  Measured on this instance:

       SELECT  '出租车'  ->  '???'
       SELECT N'出租车'  ->  '出租车'
       REGEXP_LIKE(N'出租车',  '出租车')  ->  "An invalid Pattern '???' was provided"
       REGEXP_LIKE(N'出租车', N'出租车')  ->  1

   56 v2 rows died this way; worse, 144 rows SURVIVED it -- the original and the rewrite
   were mangled identically, so they agreed with each other (rows_equal=true) while
   neither was the query we meant to run.  Every literal we emit is therefore N-prefixed.
   The column data is already NVARCHAR/NCHAR with a BIN2 collation (see migrate.py), so
   the prefix is the only thing that was missing.

2. REGEX CONSTRUCTS SQL SERVER REJECTS.  Its REGEXP_LIKE implements a narrower language
   than PostgreSQL's.  Probed directly against the server (see UNSUPPORTED below for what
   each one reports).  The paper already scopes the work to a subset of constructs, so a
   pattern using one of these is DECLINED for SQL Server -- recorded as unsupported, not
   executed and not counted as a failure.  A declined row carries no timing, which is
   honest: the baseline itself cannot run, so there is no speedup to report.

Constructs verified SUPPORTED, for the record: (?:...), (?i), (?P<n>...), lazy +?, \\d \\w
\\s, \\b, {m,n} including n>255, ^ $, [^...], alternation.
"""
from __future__ import annotations
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import re

__all__ = ["nprefix", "unsupported_reason", "UNSUPPORTED"]

# ---------------------------------------------------------------- 1. N'...' prefixing
# A T-SQL literal runs from a quote to the next quote that is not doubled. We prefix any
# literal not already carrying N (or already part of an identifier-quoted [..] name --
# those use brackets, never quotes, so they cannot collide).
_LITERAL = re.compile(r"(?<![A-Za-z0-9_@#$])(N?)('(?:[^']|'')*')")


def nprefix(sql: str) -> str:
    """Return `sql` with every string literal N-prefixed (idempotent)."""
    if not sql:
        return sql
    return _LITERAL.sub(lambda m: "N" + m.group(2), sql)


# ------------------------------------------------- 2. constructs SQL Server cannot parse
# (name, matcher, what the server reports)
UNSUPPORTED = [
    ("lookahead",      re.compile(r"\(\?="),            "invalid perl operator: (?="),
    ("neg-lookahead",  re.compile(r"\(\?!"),            "invalid perl operator: (?!"),
    ("lookbehind",     re.compile(r"\(\?<[=!]"),        "invalid perl operator: (?<"),
    ("named-group",    re.compile(r"\(\?<[A-Za-z_]"),   "invalid perl operator: (?<"),
    ("atomic-group",   re.compile(r"\(\?>"),            "invalid perl operator: (?>"),
    ("backreference",  re.compile(r"\\[1-9]"),          "invalid escape sequence: \\1"),
    ("unicode-escape", re.compile(r"\\u[0-9A-Fa-f]"),   "invalid escape sequence: \\u"),
    ("possessive",     re.compile(r"[*+?}]\+"),         "bad repetition operator: ++"),
]


def unsupported_reason(pattern: str):
    """Name of the first unsupported construct in `pattern`, or None if SQL Server can
    compile it. Detection is syntactic and deliberately conservative: it only fires on
    constructs that were confirmed to be rejected by this server."""
    if not pattern:
        return None
    for name, rx, _msg in UNSUPPORTED:
        if rx.search(pattern):
            return name
    return None


if __name__ == "__main__":
    for s in ["SELECT * FROM t WHERE c LIKE '%a%' AND REGEXP_LIKE(c, 'x''y')",
              "SELECT * FROM t WHERE c LIKE N'%a%'",
              "DECLARE @c0 NVARCHAR(50); SELECT @c0=[c] FROM [t] WHERE c LIKE '%z%';"]:
        print("  %s\n->%s\n" % (s, nprefix(s)))
    B = chr(92)          # built at runtime: a literal backslash in this file's source
    for p in ["foxes(?=.*sleep)", B + "1x", "[" + B + "u0021-" + B + "u002f]", "a++",
              "(?:ab|cd)", "(?P<n>ab)", "(overturned|jackknifed)[^.]{0,30}"]:
        print("  %-34s -> %s" % (p, unsupported_reason(p)))
