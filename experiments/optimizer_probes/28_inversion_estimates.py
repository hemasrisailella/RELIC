#!/usr/bin/env python3
"""Do the estimates drive the inversion? (Section 4, recounted on the final converter.)

Probe 26 found which partial rewrites with an OR-group prefilter compile with the residual
REGEXP_LIKE first in both written orders. For each of those, this compiles the prefilter
alone and the residual alone (SHOWPLAN only, nothing executed) and compares the optimizer's
row estimates: if the prefilter is estimated as MORE selective than the regex and is still
placed behind it, the estimates are not what orders them. Replaces probe 16's figure, which
was taken on the pre-CU10, pre-bracket campaign.

  python3 experiments/optimizer_probes/28_inversion_estimates.py      ->  mssql_inversion_estimates.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, re, json, collections, xml.etree.ElementTree as ET
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from harness_statements import build_assign_any
from tsql_compat import nprefix
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
NS = "{http://schemas.microsoft.com/sqlserver/2004/07/showplan}"


def est_rows(cur, sql):
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); x = cur.fetchone()[0]
        while cur.nextset():
            try: x = cur.fetchone()[0]
            except Exception: pass
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    st = ET.fromstring(x).find(f".//{NS}StmtSimple")
    return float(st.get("StatementEstRows"))


def main():
    inv = [r for r in json.load(open(_loc(_OLD_HERE, "mssql_inversion_recount.json")))
           if r.get("or_group") and r.get("like_first") == "regex" and r.get("regex_first") == "regex"]
    want = collections.defaultdict(set)
    for r in inv:
        want[r["ds"]].add(r["qid"])
    s1 = Stage1Converter(min_len=1, engine="sqlserver")
    tok = _rt.set_column_newline(True)                    # the deployed (sound) rule
    out = []
    try:
        for ds, qids in sorted(want.items()):
            rows = [r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8")) if r["qid"] in qids]
            con, cur = M.connect(rows[0]["db"]); types = {}
            for r in rows:
                tbl, col = r["table"], r["column"]
                lit = r["inst_regex"].replace("'", "''")
                res = s1.convert(f"select * from {tbl} where regexp_like({col},N'{lit}')")
                body = (res.naive_query or "").split(" where ", 1)[1]
                mm = re.search(r"\bAND\s+REGEXP_LIKE\b", body, re.I)
                pf, rx = body[:mm.start()].strip(), body[mm.start() + 4:].strip()
                if (tbl, col) not in types:
                    types[(tbl, col)] = M.get_coltypes(cur, tbl)
                q = lambda w: nprefix(build_assign_any(f"select * from {tbl} where {w}", tbl, types[(tbl, col)], False))
                try:
                    e_pf, e_rx = est_rows(cur, q(pf)), est_rows(cur, q(rx))
                except Exception as e:
                    out.append(dict(ds=ds, qid=r["qid"], error=str(e)[:80])); continue
                out.append(dict(ds=ds, qid=r["qid"], table=tbl, column=col, prefilter=pf[:300],
                                est_prefilter=e_pf, est_regex=e_rx, pf_more_selective=e_pf < e_rx))
            con.close()
            print(f"{ds}: {len(rows)} inverted OR-group rewrites estimated", flush=True)
    finally:
        _rt._COL_NEWLINE.reset(tok)
    ok = [r for r in out if "error" not in r]
    more = [r for r in ok if r["pf_more_selective"]]
    ex = min(ok, key=lambda r: r["est_prefilter"] / max(r["est_regex"], 1)) if ok else None
    summ = dict(inverted=len(inv), estimated=len(ok), errors=len(out) - len(ok),
                prefilter_more_selective=len(more), most_extreme=ex)
    json.dump(dict(summary=summ, rows=out), open(_loc(_OLD_HERE, "mssql_inversion_estimates.json"), "w"), indent=1)
    print(json.dumps(summ, indent=1)[:1500])


if __name__ == "__main__":
    main()
