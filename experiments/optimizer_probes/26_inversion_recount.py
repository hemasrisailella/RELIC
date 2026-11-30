#!/usr/bin/env python3
"""Does the optimizer still put the REGEX ahead of the prefilter? (Section 6.3, recounted)

Section 6.3 found that on bounded-length columns every partial rewrite whose prefilter is
an OR group compiled with the REGEX first, in EITHER written order -- 476 of 590. Probe 24
showed the OR-group population survived bracket classes (507). This checks the inversion
itself: compile both written orders, SHOWPLAN only, and read which conjunct the optimizer
put first in the compiled predicate.

  python3 experiments/optimizer_probes/26_inversion_recount.py --datasets dsb,tpcds,tpch
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, re, json, argparse, collections, xml.etree.ElementTree as ET
HERE = os.path.dirname(os.path.abspath(__file__))
SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
NS = '{http://schemas.microsoft.com/sqlserver/2004/07/showplan}'
import harness as M
from harness_statements import build_assign_any
from tsql_compat import nprefix, unsupported_reason
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter


def compiled_order(cur, sql):
    """Returns ('regex'|'like'|None, where_the_conjunction_was_evaluated)."""
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); x = cur.fetchone()[0]
        while cur.nextset():
            try: x = cur.fetchone()[0]
            except Exception: pass
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    t = ET.fromstring(x)
    site = "Filter" if any(o.get("PhysicalOp") == "Filter" for o in t.iter(f"{NS}RelOp")) else "Scan"
    for p in t.iter(f"{NS}Predicate"):
        blob = "".join(s.get("ScalarString") or "" for s in p.iter(f"{NS}ScalarOperator")
                       if s.get("ScalarString"))
        low = blob.lower()
        ir, il = low.find("regexp_like"), low.find(" like ")
        if ir < 0 and il < 0:
            continue
        if ir >= 0 and il >= 0:
            return ("regex" if ir < il else "like"), site
        return ("regex" if ir >= 0 else "like"), site
    return None, site


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets", default="dsb,tpcds,tpch")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    s1 = Stage1Converter(min_len=1, engine="sqlserver")
    tok = _rt.set_column_newline(True)
    out = []
    try:
        for ds in a.datasets.split(","):
            rows = list(csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8")))
            con, cur = M.connect(rows[0]["db"])
            M.ensure_indexes(cur, ds, _L())
            types, n = {}, 0
            for r in rows:
                if a.limit and n >= a.limit:
                    break
                if unsupported_reason(r["inst_regex"]):
                    continue
                lit = r["inst_regex"].replace("'", "''")
                q = f"select * from {r['table']} where regexp_like({r['column']},'{lit}')"
                try:
                    res = s1.convert(q)
                except Exception:
                    continue
                if not res.translatable or res.status != "partial":
                    continue
                naive = res.naive_query or ""
                m = re.search(r"\bAND\s+REGEXP_LIKE\b", naive, re.I)
                if not m:
                    continue
                w = naive.split(" where ", 1)
                if len(w) < 2:
                    continue
                body = w[1]
                mm = re.search(r"\bAND\s+REGEXP_LIKE\b", body, re.I)
                pf, rx = body[:mm.start()].strip(), body[mm.start() + 4:].strip()
                tbl, col = r["table"], r["column"]
                if (tbl, col) not in types:
                    types[(tbl, col)] = M.get_coltypes(cur, tbl)
                rec = dict(ds=ds, qid=r["qid"], or_group=(" OR " in pf.upper()),
                           n_like=len(re.findall(r"\bLIKE\b", pf, re.I)))
                try:
                    for lab, body2 in (("like_first", f"{pf} AND {rx}"),
                                       ("regex_first", f"{rx} AND {pf}")):
                        s = nprefix(build_assign_any(
                            f"select * from {tbl} where {body2}", tbl, types[(tbl, col)], False))
                        o, site = compiled_order(cur, s)
                        rec[lab], rec["site"] = o, site
                except Exception as e:
                    rec["error"] = str(e)[:60]
                out.append(rec); n += 1
                if n % 100 == 0:
                    print(f"  {ds} {n} ...", flush=True)
            con.close()
            print(f"{ds}: {n} partial rewrites compiled", flush=True)
    finally:
        _rt._COL_NEWLINE.reset(tok)
    json.dump(out, open(_loc(_OLD_HERE, "mssql_inversion_recount.json"), "w"), indent=1)

    ok = [r for r in out if "error" not in r and r.get("like_first")]
    print(f"\n==== inversion recount: {len(ok)} partial rewrites ====")
    print(f"  evaluated in: {dict(collections.Counter(r['site'] for r in ok))}")
    for lab, sub in (("OR-group prefilter", [r for r in ok if r["or_group"]]),
                     ("single-LIKE prefilter", [r for r in ok if not r["or_group"]])):
        if not sub: continue
        inv = sum(1 for r in sub if r["like_first"] == "regex")
        both = sum(1 for r in sub if r["like_first"] == "regex" and r["regex_first"] == "regex")
        print(f"\n  {lab}  n={len(sub)}")
        print(f"     compiled REGEX-first although written LIKE-first : {inv} ({100*inv/len(sub):.1f}%)")
        print(f"     REGEX-first in BOTH written orders (true inversion): {both} ({100*both/len(sub):.1f}%)")
    print("\n  published Sec 6.3: 476/590 OR-group inverted; 114 single-LIKE kept order")


class _L:
    def info(self, m): pass
    def warning(self, m): pass
    def error(self, m): print(m)


if __name__ == "__main__":
    main()
