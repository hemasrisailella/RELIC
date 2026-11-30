#!/usr/bin/env python3
"""Does the order-inversion phenomenon survive bracket classes? (contribution 2)

Section 6.3's inversion evidence is specifically about partial rewrites whose prefilter is
an OR GROUP: 476 of 590 on bounded-length columns compiled with the REGEX ahead of the
prefilter. Bracket classes collapse disjunctions into single LIKE terms, so the population
that needs forcing may have shrunk. This counts it, under the deployed converter.

Stage 1 only -- the unforced form is what Section 6.3 analysed -- so no database is needed.
The column-newline context is pinned CONSERVATIVE, matching the sound dot rule (the data
scan no longer participates in correctness).

  python3 experiments/optimizer_probes/24_or_group_census.py
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, re, json, collections
HERE = os.path.dirname(os.path.abspath(__file__))
SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
from tsql_compat import unsupported_reason
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter

DATASETS = ["bird", "dblp", "dsb", "enron", "imdb", "prosite", "tpcds", "tpch", "us_acc", "webpages"]
# the three datasets whose target columns are bounded-length: Section 6.3's inversion set
BOUNDED = {"dsb", "tpcds", "tpch"}
LIKE = re.compile(r"\bLIKE\b", re.I)


def prefilter_of(naive):
    """The LIKE part of a partial rewrite: everything before the residual REGEXP_LIKE."""
    m = re.search(r"\bAND\s+REGEXP_LIKE\b", naive, re.I)
    if not m:
        return None
    w = naive.split(" where ", 1)
    return (w[1][:m.start() - len(w[0]) - 7] if len(w) > 1 else naive[:m.start()]).strip()


def main():
    s1 = Stage1Converter(min_len=1, engine="sqlserver")
    tok = _rt.set_column_newline(True)              # conservative; the sound rule
    try:
        rows_out, per_ds = [], {}
        for ds in DATASETS:
            rows = list(csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8")))
            c = collections.Counter()
            for r in rows:
                if unsupported_reason(r["inst_regex"]):
                    c["re2-unsupported"] += 1; continue
                q = (f"select * from {r['table']} where "
                     f"regexp_like({r['column']},'{r['inst_regex'].replace(chr(39), chr(39)*2)}')")
                try:
                    res = s1.convert(q)
                except Exception:
                    c["error"] += 1; continue
                if not res.translatable:
                    c["impossible"] += 1; continue
                if res.status != "partial":
                    c["complete"] += 1; continue
                c["partial"] += 1
                pf = prefilter_of(res.naive_query or "")
                if pf is None:
                    c["partial-noprefilter"] += 1; continue
                n_like = len(LIKE.findall(pf))
                if " OR " in pf.upper():
                    c["partial OR-group"] += 1
                else:
                    c["partial single-LIKE"] += 1
                rows_out.append(dict(ds=ds, qid=r["qid"], n_like=n_like,
                                     or_group=(" OR " in pf.upper()),
                                     bounded=(ds in BOUNDED), prefilter=pf[:200]))
            per_ds[ds] = dict(c)
            print(f"  {ds:9} {dict(c)}", flush=True)
        json.dump(dict(per_dataset=per_ds, partials=rows_out),
                  open(_loc(_OLD_HERE, "mssql_or_group_census.json"), "w"), indent=1)
    finally:
        _rt._COL_NEWLINE.reset(tok)

    print("\n==== partial rewrites, by prefilter shape (deployed converter) ====")
    for scope, sub in (("BOUNDED-length columns (dsb, tpcds, tpch) -- Sec 6.3's inversion set",
                        [r for r in rows_out if r["bounded"]]),
                       ("the other seven datasets", [r for r in rows_out if not r["bounded"]]),
                       ("ALL datasets", rows_out)):
        if not sub:
            print(f"\n  {scope}: none"); continue
        org = sum(1 for r in sub if r["or_group"])
        print(f"\n  {scope}")
        print(f"     partial rewrites          {len(sub):6,}")
        print(f"     prefilter has an OR group {org:6,}  ({100*org/len(sub):.1f}%)")
        print(f"     prefilter is single-LIKEs {len(sub)-org:6,}")
    print("\n  Section 6.3 (published, pre-bracket): 590 partials on bounded columns, "
          "476 with an OR group, 114 single-LIKE; 2,668 partials on the other seven.")


if __name__ == "__main__":
    main()
