#!/usr/bin/env python3
"""Full-corpus census: how many forced rewrites have a prefilter that COULD seek?

One objection to Stage 2 is that wrapping the prefilter in CASE makes it non-SARGable. That is true
of CASE in general; the question is whether it costs anything on the population CASE is
actually applied to. Stage 2 forces an order only for PARTIAL rewrites, whose prefilter is
a necessary-literal substring test, and a leading-% LIKE cannot seek whatever wraps it.

Every pattern x every dataset -- 1,000 x 10 -- compiled through the real Stage 1 + Stage 2,
SHOWPLAN-free (no execution). For each rewrite we record the mechanism and whether its LIKE
literals could support a seek at all:

  any_anchored   at least one literal starts with a non-wildcard  (upper bound: an AND of
                 conjuncts can seek on any one of them)
  all_anchored   every literal does                               (lower bound: an OR of
                 branches can only seek if every branch can)

Reported per mechanism and per translatability stratum, so the claim is not resting on
whichever patterns happen to sort first in the library.

  python3 experiments/optimizer_probes/21_sarg_census.py [--out mssql_sarg_census.json]
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, re, json, argparse, collections
HERE = os.path.dirname(os.path.abspath(__file__))
SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from harness_statements import column_has_newline
from tsql_compat import unsupported_reason
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
from relic.stage2_optimize import Stage2Optimizer
from relic.engines import make_engine
from relic.config import engine_creds

LIT = re.compile(r"LIKE\s+N?'((?:[^']|'')*)'", re.I)
DATASETS = ["bird", "dblp", "dsb", "enron", "imdb", "prosite", "tpcds", "tpch", "us_acc", "webpages"]


def anchored(p):
    """Could this LIKE literal support a seek? Needs a literal first character."""
    return bool(p) and p[0] not in "%_["


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets", default=",".join(DATASETS))
    ap.add_argument("--out", default="mssql_sarg_census.json")
    a = ap.parse_args()
    lib = {r["pattern_id"]: r for r in csv.DictReader(
        open(_loc(_OLD_PROJ, "RELIC", "patterns", "pattern_library.csv"), encoding="utf-8"))}
    out = []
    for ds in a.datasets.split(","):
        rows = list(csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8")))
        db = rows[0]["db"]
        con, cur = M.connect(db)
        _e, _c = engine_creds("sqlserver")
        eng = make_engine("sqlserver", _c); ec = eng.connect(db)
        s1 = Stage1Converter(min_len=1, engine="sqlserver")
        nl = {}
        for i, r in enumerate(rows, 1):
            if unsupported_reason(r["inst_regex"]):
                continue
            tbl, col = r["table"], r["column"]
            if (tbl, col) not in nl:
                nl[(tbl, col)] = column_has_newline(cur, tbl, col)
            oq = f"select * from {tbl} where regexp_like({col},N'{r['inst_regex']}')"
            try:
                tok = _rt.set_column_newline(nl[(tbl, col)])
                try: c = s1.convert(oq)
                finally: _rt._COL_NEWLINE.reset(tok)
                if not c.translatable:
                    continue
                o = Stage2Optimizer(ec, engine="sqlserver", min_len=1, db=eng).optimize(c)
            except Exception:
                continue
            pats = LIT.findall(o.optimized_query)
            if not pats:
                continue
            L = lib.get(r["pattern_id"], {})
            out.append(dict(ds=ds, qid=r["qid"], pattern_id=r["pattern_id"],
                            mech=o.mechanism, n_lit=len(pats),
                            any_anchored=any(anchored(p) for p in pats),
                            all_anchored=all(anchored(p) for p in pats),
                            translatability=L.get("translatability", "?"),
                            family=L.get("family", "?"), source=L.get("source", "?")))
            if i % 250 == 0:
                print(f"  {ds} {i}/{len(rows)} ({len(out)} kept)", flush=True)
        con.close()
        print(f"{ds}: done, {len(out)} cumulative", flush=True)
    json.dump(out, open(_loc(_OLD_HERE, a.out), "w"), indent=1)
    report(out)


def report(out):
    n = len(out)
    print(f"\n==== full-corpus census: {n:,} rewrites "
          f"({len({r['pattern_id'] for r in out})} distinct patterns, "
          f"{len({r['ds'] for r in out})} datasets) ====\n")
    print(f"{'mechanism':10} {'rewrites':>9} {'share':>7} {'any literal anchored':>21} {'all anchored':>14}")
    for m in ("plain", "case", "offset0"):
        v = [r for r in out if r["mech"] == m]
        if not v: continue
        print(f"{m:10} {len(v):9,} {100*len(v)/n:6.1f}% "
              f"{sum(r['any_anchored'] for r in v):10,} ({100*sum(r['any_anchored'] for r in v)/len(v):5.1f}%) "
              f"{sum(r['all_anchored'] for r in v):8,} ({100*sum(r['all_anchored'] for r in v)/len(v):4.1f}%)")
    print()
    print("forced rewrites only (case + offset0), by translatability stratum:")
    f = [r for r in out if r["mech"] in ("case", "offset0")]
    for t in sorted({r["translatability"] for r in f}):
        v = [r for r in f if r["translatability"] == t]
        print(f"   {t:12} n={len(v):6,}  any anchored {sum(r['any_anchored'] for r in v):5,} "
              f"({100*sum(r['any_anchored'] for r in v)/len(v):.1f}%)")
    print()
    c = [r for r in out if r["mech"] == "case"]
    if c:
        print(f"CASE-mechanism rewrites: {len(c):,} over "
              f"{len({r['pattern_id'] for r in c})} distinct patterns and "
              f"{len({r['ds'] for r in c})} datasets")
        print(f"   with ANY seekable literal: {sum(r['any_anchored'] for r in c):,} "
              f"({100*sum(r['any_anchored'] for r in c)/len(c):.2f}%)")
        print(f"   top families: {collections.Counter(r['family'] for r in c).most_common(5)}")


if __name__ == "__main__":
    main()
