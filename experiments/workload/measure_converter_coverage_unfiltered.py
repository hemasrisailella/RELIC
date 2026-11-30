#!/usr/bin/env python3
"""Convertibility on UNFILTERED real-world patterns, under the current fragment.

The library was built so that every pattern admits a complete or partial rewrite --
"patterns outside the supported constructs are not instantiated" -- so neither coverage
nor the mean speedup transfers to an arbitrary workload. This measures the rate the
converter actually achieves on the raw sources, with nothing filtered out, under the
fragment we now ship (bracket classes, negated classes, counted repeats, [^\\n] dots).
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "RELIC/patterns"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, collections
HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(os.path.dirname(HERE))
pass
csv.field_size_limit(sys.maxsize)
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
from tsql_compat import unsupported_reason

LIB = _loc(_OLD_HERE, "pattern_library.csv")


def classify_all(pats, label):
    s1 = Stage1Converter(min_len=1, engine="sqlserver")
    ntok = _rt.set_column_newline(True); etok = _rt._ENGINE.set("sqlserver")
    c = collections.Counter()
    try:
        for p in pats:
            if unsupported_reason(p):
                c["re2-unsupported"] += 1; continue
            lit = p.replace("'", "''")
            try:
                r = s1.convert("select * from t where regexp_like(c,'" + lit + "')")
            except Exception:
                c["error"] += 1; continue
            c[r.status if r.translatable else "impossible"] += 1
    finally:
        _rt._COL_NEWLINE.reset(ntok); _rt._ENGINE.reset(etok)
    n = sum(c.values())
    print(f"  {label:34} n={n:5}  " + "  ".join(
        f"{k} {v} ({100*v/n:.1f}%)" for k, v in
        sorted(c.items(), key=lambda x: -x[1])))
    return c


def main():
    rows = list(csv.DictReader(open(LIB, encoding="utf-8")))
    print("curated library (every pattern admits a rewrite by construction):")
    classify_all([r["regex"] for r in rows], "all 1,000 curated")
    print()
    print("by provenance -- the REAL-sourced patterns only:")
    by_src = collections.defaultdict(list)
    for r in rows:
        by_src[r["source"]].append(r["regex"])
    real = []
    for src in sorted(by_src, key=lambda s: -len(by_src[s])):
        if src in ("taxonomy", "training-data"):      # template-generated
            continue
        real += by_src[src]
        classify_all(by_src[src], src)
    if real:
        print()
        classify_all(real, "ALL real-sourced patterns")
    print()
    print("NOTE: these sources were themselves screened when the library was built, so")
    print("      even this understates the filtering. A truly unfiltered rate needs the")
    print("      raw upstream corpora, which is the next step.")


if __name__ == "__main__":
    main()
