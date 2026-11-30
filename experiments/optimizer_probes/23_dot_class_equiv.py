#!/usr/bin/env python3
"""Differential test of the [^\\n] dot rule: does it hold for EVERY pattern shape?

The old rule made '.' exact by scanning the column for newlines, which is not a semantic
equivalence. The proposed rule is query-determined: with the 's' flag '.' is '_', without
it '.' is exactly [^\\n]. This runs the regex and its translation over a newline-rich
corpus on the live engine and compares row sets exactly.

Two populations:
  shapes   hand-written patterns covering every way a dot can appear -- bare, counted,
           optional, starred, escaped, inside a class, beside ESCAPE-forcing literals,
           in alternations, anchored and not, with and without the 's' flag
  library  all 1,000 real patterns

  python3 experiments/optimizer_probes/23_dot_class_equiv.py
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json, argparse, collections
HERE = os.path.dirname(os.path.abspath(__file__))
SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from tsql_compat import nprefix, unsupported_reason
from relic import translate as T
from relic.stage1_convert import _classify

# every shape a dot can take, plus the things that must NOT be treated as a dot
SHAPES = [
    "a.c", ".bc", "ab.", "a..c", "^a.c$", "a.c$", "^a.c",
    "a.{2}c", "a.{1,3}c", "a.?c", "a.*c", "a.+c",
    r"a\.c", "a[.]c", r"a\\.c",
    "a.[bc]d", "a[^bc].d", "a.[a-z]c",
    "(a.c|x.z)", "(a|b).c", "a(.|x)c",
    "a%c", "a_c", "a.%c", "a.[x]c", "a.]c", "a.[c",
    "a.c.e", "...", "a.", ".",
    "[0-9].[0-9]", "a.{3}", "x.{2,4}y",
]
# strings that put a newline, CR and tab in every position
CORPUS = ["abc", "a\nc", "a\rc", "a\tc", "axc", "ac", "a c", "abcc", "a\n\nc",
          "\nabc", "abc\n", "a.c", "a\\c", "a%c", "a_c", "a[c", "a]c", "a^c", "a-c",
          "xbz", "xyz", "x\nz", "aXc", "A\nC", "ab\ncd", "a\nb\nc", "1.2", "1\n2",
          "a\r\nc", "abcde", "", " ", "\n", "a\n", "\na", "aa\ncc", "a\tb\nc"]


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--skip-library", action="store_true")
    a = ap.parse_args()
    con, cur = M.connect("enron")
    cur.execute("IF OBJECT_ID('tempdb..#dc') IS NOT NULL DROP TABLE #dc")
    cur.execute("CREATE TABLE #dc(id INT PRIMARY KEY, s NVARCHAR(400) "
                "COLLATE Latin1_General_100_BIN2)")
    for i, v in enumerate(CORPUS):
        cur.execute("INSERT INTO #dc VALUES (?, ?)", i, v)
    print(f"corpus: {len(CORPUS)} strings, "
          f"{sum(1 for v in CORPUS if chr(10) in v)} containing a newline\n")

    _et = T._ENGINE.set("sqlserver")

    def rowset(pred):
        cur.execute(f"SELECT id FROM #dc WHERE {pred} ORDER BY id")
        return tuple(r[0] for r in cur.fetchall())

    def check(pat, flags=""):
        """Return (verdict, detail). Compares the regex's rows to the translation's."""
        ftok = T.set_pattern_flags(flags)
        try:
            try:
                pred, status, _form = _classify(pat, "s", 1, "sqlserver")
            except Exception as e:
                return "translate-error", f"{type(e).__name__}: {str(e)[:60]}"
        finally:
            T._PATTERN_FLAGS.reset(ftok)
        if not pred or status != "complete":
            return "not-exact", status
        # the pattern is a SQL literal: double its quotes. The flags argument must NOT be
        # N-prefixed -- regexp_like rejects nvarchar for argument 3 -- so build it by hand
        # rather than running nprefix over the whole call.
        lit = pat.replace("'", "''")
        fl = f", '{flags}'" if flags else ""
        try:
            want = rowset(f"REGEXP_LIKE(s, N'{lit}'{fl})")
            got = rowset(nprefix(pred))
        except Exception as e:
            return "sql-error", str(e).split("SQL Server]")[-1][:70]
        return ("agree", "") if want == got else ("DIFFER", f"regex={want} like={got}")

    for label, on in (("flag OFF (today: dot declines)", False),
                      ("flag ON  (proposed [^NL] rule)", True)):
        T._DOT_AS_CLASS = on
        print(f"===== {label} =====")
        c = collections.Counter(); bad = []; notex = []
        for pat in SHAPES:
            v, d = check(pat)
            c[v] += 1
            if v in ("DIFFER", "sql-error", "translate-error"): bad.append((pat, "", v, d))
            if v == "not-exact": c.setdefault, notex.append(pat)
        # the 's' flag must still give '_' and still agree
        for pat in ("a.c", "a.*c", "a.{2}c"):
            v, d = check(pat, "s"); c[f"s-flag:{v}"] += 1
            if v in ("DIFFER", "sql-error", "translate-error"): bad.append((pat, "s", v, d))
        print(f"  shapes ({len(SHAPES)} + 3 with 's'): {dict(c)}")
        for p, f, v, d in bad:
            print(f"     !! {p!r:18} flags={f!r:4} {v:16} {d}")
        if notex:
            print(f"     not-exact (expected for unbounded dots): {notex}")
        print()

    if not a.skip_library:
        rows = list(csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "pattern_library.csv"), encoding="utf-8")))
        for label, on in (("flag OFF", False), ("flag ON ", True)):
            T._DOT_AS_CLASS = on
            c = collections.Counter(); bad = []
            for r in rows:
                if unsupported_reason(r["regex"]): c["re2-unsupported"] += 1; continue
                v, d = check(r["regex"])
                c[v] += 1
                if v in ("DIFFER", "sql-error"): bad.append((r["pattern_id"], r["regex"], v, d))
            print(f"library, {label}: {dict(c)}")
            for pid, rx, v, d in bad[:10]:
                print(f"     !! {pid} {rx[:46]!r} {v} {d}")
            print()
    con.close()


if __name__ == "__main__":
    main()
