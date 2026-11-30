#!/usr/bin/env python3
"""Convertibility on the RAW upstream corpora -- nothing filtered.

The library keeps only patterns that admit a rewrite, so its 596/404 split says nothing
about an arbitrary workload. These are the untouched sources the library was mined from:
7,900 community regexes (regex101 via HuggingFace), the n-gram paper's Enron and Webpages
query sets, and the StructuredRegex benchmark. Every pattern is classified, including the
ones that cannot be rewritten at all and the ones SQL Server's RE2 cannot even compile.
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "RELIC/patterns"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, collections
HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(os.path.dirname(HERE))
EXT = _loc(_OLD_PROJ, "pattern_library", "external_queries")
pass
csv.field_size_limit(sys.maxsize)
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
from tsql_compat import unsupported_reason

# Patterns are passed as N'...', as every harness and the deployed pipeline pass them: a
# plain literal is converted to the code page first, so Stage 1 declines a non-ASCII one.
# A branch cap is REQUIRED here. Section 3.3 says Algorithm 1 applies none, leaving the
# cost "to Stage 4 to catch per query" -- but Stage 4 is gone, and on real-world input the
# uncapped expansion does not merely get slow, it hangs: pattern 7853 of the community
# corpus, an 831-character Spanish date regex whose nested alternations multiply out, ran
# for 4.6 hours without the 4-second per-pattern budget firing. With a 10,000-branch cap
# it classifies as `partial` in 7.6 s. Patterns that exceed the cap are therefore counted
# as not-completely-convertible, which is what any deployed converter would have to do.
BRANCH_CAP = 10000
_rt.set_branch_cap(BRANCH_CAP)


def load():
    out = collections.OrderedDict()
    hf = []
    with open(os.path.join(EXT, "hf_regex.jsonl"), encoding="utf-8", errors="replace") as f:
        for line in f:
            try: hf.append(json.loads(line)["regex"])
            except Exception: pass
    out["regex101 / HuggingFace (community)"] = hf
    for nm, fn in (("n-gram paper: Enron", "repo_regexes_enron.txt"),
                   ("n-gram paper: Webpages", "repo_regexes_webpages.txt")):
        p = os.path.join(EXT, fn)
        if os.path.exists(p):
            out[nm] = [l.rstrip("\n") for l in open(p, encoding="utf-8", errors="replace") if l.strip()]
    streg = []
    for split in ("train", "dev", "teste", "testi"):
        p = os.path.join(EXT, "streg", split + ".tsv")
        if not os.path.exists(p): continue
        for line in open(p, encoding="utf-8", errors="replace"):
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 2 and parts[1].strip():
                streg.append(parts[1].strip())
    if streg: out["StructuredRegex benchmark"] = streg
    return out


_ENGINE_CUR = None


def engine_accepts(p):
    """Does SQL Server itself compile the pattern? REGEXP_LIKE over a one-row constant: no
    table is read. None if the engine is unreachable."""
    global _ENGINE_CUR
    try:
        if _ENGINE_CUR is None:
            import pyodbc
            _ENGINE_CUR = pyodbc.connect(('DRIVER={ODBC Driver 18 for SQL Server};' + "SERVER=" + _layout.MSSQL_SERVER + ";" + "UID=" + _layout.MSSQL_USER + ";" + "PWD=" + _layout.MSSQL_PASSWORD + ";" + 'TrustServerCertificate=yes;Encrypt=optional;DATABASE=master'), autocommit=True, timeout=10).cursor()
        _ENGINE_CUR.execute("SELECT CASE WHEN REGEXP_LIKE(N'x', N'" + p.replace("'", "''") + "') THEN 1 ELSE 0 END")
        _ENGINE_CUR.fetchall()
        return True
    except Exception as e:
        return False if "42000" in str(e) or "invalid" in str(e).lower() else None


RECORDS = []


def classify(pats, label):
    import time
    s1 = Stage1Converter(min_len=1, engine="sqlserver")
    ntok = _rt.set_column_newline(True); etok = _rt._ENGINE.set("sqlserver")
    c = collections.Counter(); t0 = time.time()
    print(f"\n  {label}  (n={len(pats):,}) ...", flush=True)
    try:
        for i, p in enumerate(pats, 1):
            if i % 50 == 0:
                print(f"     {i:,}/{len(pats):,}  {dict(c)}  [{time.time()-t0:.0f}s]", flush=True)
            if not p: continue
            if unsupported_reason(p):
                c["re2-rejects"] += 1; continue
            open("/tmp/convertibility_cur.txt", "w").write(f"{label}|{i}|{p[:120]!r}")
            try:
                r = s1.convert("select * from t where regexp_like(c,N'" + p.replace("'", "''") + "')")
            except Exception:
                c["converter-error"] += 1; continue
            st = r.status if r.translatable else "impossible"
            c[st] += 1
            eng = engine_accepts(p)
            if eng is False:
                c[st + ", engine rejects"] += 1
            RECORDS.append(dict(source=label, i=i, status=st, engine_accepts=eng))
    finally:
        _rt._COL_NEWLINE.reset(ntok); _rt._ENGINE.reset(etok)
    n = sum(v for k, v in c.items() if "," not in k) or 1
    print(f"  {label} DONE  (n={n:,}, {time.time()-t0:.0f}s)")
    for k in ("complete", "partial", "impossible", "re2-rejects", "converter-error"):
        if c[k]:
            print(f"     {k:18} {c[k]:6,}  {100*c[k]/n:5.1f}%   (engine rejects {c[k + ', engine rejects']:,})")
    return c


def main():
    srcs = load()
    tot = collections.Counter()
    per = collections.OrderedDict()
    for lab, pats in srcs.items():
        c = classify(pats, lab)
        per[lab] = dict(c)
        tot += c
    n = sum(v for k, v in tot.items() if "," not in k)
    print("\n" + "=" * 62)
    print(f"  ALL RAW SOURCES COMBINED  (n={n:,})")
    for k in ("complete", "partial", "impossible", "re2-rejects", "converter-error"):
        if tot[k]:
            print(f"     {k:18} {tot[k]:6,}  {100*tot[k]/n:5.1f}%")
    usable = tot["complete"] + tot["partial"]
    print(f"\n  admits SOME rewrite (complete or partial): {usable:,} / {n:,} = {100*usable/n:.1f}%")
    print(f"  curated library for comparison           : 1,000 / 1,000 = 100.0%")
    out = _loc(_OLD_HERE, "convertibility_raw.json")
    json.dump(dict(branch_cap=BRANCH_CAP, per_source=per, combined=dict(tot),
                   n=n, rewritable=usable, rewritable_pct=round(100*usable/n, 1)),
              open(out, "w"), indent=1)
    with open(_loc(_OLD_HERE, "convertibility_raw_records.jsonl"), "w") as f:
        for r in RECORDS:
            f.write(json.dumps(r) + "\n")
    print("  wrote " + out)


if __name__ == "__main__":
    main()
