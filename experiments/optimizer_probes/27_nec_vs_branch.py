#!/usr/bin/env python3
"""Algorithm 1 prefers Nec over branch-wise B. Is that the right preference?

For 'abc|x[0-9]{3}', Nec gives (%abc% OR %x%) AND regex, while the branch
split gives %abc% OR (%x% AND regex(x[0-9]{3})) -- which skips the regex entirely on every
row matching 'abc'. The dispatcher's preference is asserted, never measured. This builds
both forms where both exist and times them, with index, warm.

  python3 experiments/optimizer_probes/27_nec_vs_branch.py --dataset enron --n 60
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, re, json, math, argparse, statistics as st
HERE = os.path.dirname(os.path.abspath(__file__))
SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from harness_statements import build_assign_any
from tsql_compat import nprefix, unsupported_reason
from relic import translate as _rt
from relic.translate import branch_split, necessary_prefilter, _sql_quote


def warm(cur, sql):
    """Discarded warm-up, then one measured WARM execution. M.run_xml starts with
    CHECKPOINT + DBCC DROPCLEANBUFFERS (a cold run); the flush is suppressed for the
    measured run so the timing follows the paper's warm protocol."""
    cur.execute("SET STATISTICS XML OFF"); cur.execute(sql)
    while cur.nextset(): pass
    _cold = M.cold
    M.cold = lambda _cur: None
    try:
        return M.run_xml(cur, sql)
    finally:
        M.cold = _cold


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="enron"); ap.add_argument("--n", type=int, default=60)
    a = ap.parse_args()
    rows = list(csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{a.dataset}.csv"), encoding="utf-8")))
    con, cur = M.connect(rows[0]["db"])
    M.ensure_indexes(cur, a.dataset, _L())
    tok = _rt.set_engine("sqlserver") if hasattr(_rt, "set_engine") else _rt._ENGINE.set("sqlserver")
    ntok = _rt.set_column_newline(True)
    types, out = {}, []
    try:
        for r in rows:
            if len(out) >= a.n:
                break
            if unsupported_reason(r["inst_regex"]):
                continue
            pat, tbl, col = r["inst_regex"], r["table"], r["column"]
            try:
                bs = branch_split(pat, col, min_len=1)
                nec = necessary_prefilter(pat, col, min_len=1)
            except Exception:
                continue
            # the contested population: both forms exist, and Nec is what the dispatcher takes
            if bs is None or nec is None:
                continue
            if bs[1] == "complete":          # branch-split-complete is already preferred
                continue
            esc = _sql_quote(pat)
            forms = {"orig":  f"select * from {tbl} where regexp_like({col},N'{esc}')",
                     "nec":   f"select * from {tbl} where {nec} AND REGEXP_LIKE({col}, '{esc}')",
                     "branch": f"select * from {tbl} where {bs[0]}"}
            if (tbl, col) not in types:
                types[(tbl, col)] = M.get_coltypes(cur, tbl)
            rec = dict(qid=r["qid"], regex=pat[:80], n_like_nec=len(re.findall(r"\bLIKE\b", nec, re.I)),
                       n_like_branch=len(re.findall(r"\bLIKE\b", bs[0], re.I)))
            try:
                for nm, q in forms.items():
                    res = warm(cur, nprefix(build_assign_any(q, tbl, types[(tbl, col)], False)))
                    rec[nm + "_s"], rec[nm + "_rows"] = res["cold_s"], res["actual_rows"]
            except Exception as e:
                print(f"  {r['qid']} exec error {str(e).split('SQL Server]')[-1][:60]}"); continue
            rec["rows_agree"] = len({rec["orig_rows"], rec["nec_rows"], rec["branch_rows"]}) == 1
            out.append(rec)
            print(f"  [{len(out)}/{a.n}] {rec['qid']:12} orig {rec['orig_s']:7.3f}  "
                  f"nec {rec['nec_s']:7.3f}  branch {rec['branch_s']:7.3f}  "
                  f"rows_ok={rec['rows_agree']}", flush=True)
            json.dump(out, open(_loc(_OLD_HERE, f"mssql_nec_vs_branch_{a.dataset}.json"), "w"), indent=1)
    finally:
        _rt._COL_NEWLINE.reset(ntok)
    con.close()

    ok = [r for r in out if r.get("rows_agree")]
    def geo(v): return math.exp(sum(math.log(x) for x in v) / len(v)) if v else float("nan")
    print(f"\n==== {a.dataset}: Nec vs branch-split, n={len(ok)} (with index, warm) ====")
    print(f"  row counts agree: {sum(1 for r in out if r.get('rows_agree'))}/{len(out)}")
    for nm in ("nec", "branch"):
        sp = [r["orig_s"] / r[nm + "_s"] for r in ok if r[nm + "_s"]]
        print(f"  {nm:7} geo speedup {geo(sp):7.2f}x   median {st.median(sp):7.2f}x   "
              f"median LIKE terms {st.median([r['n_like_' + nm] for r in ok]):.0f}")
    w = sum(1 for r in ok if r["branch_s"] < r["nec_s"])
    print(f"\n  branch-split faster than Nec on {w}/{len(ok)}"
          f"   geo ratio nec/branch {geo([max(r['nec_s'], 0.001)/max(r['branch_s'], 0.001) for r in ok]):.2f}x")


class _L:
    def info(self, m): pass
    def warning(self, m): pass
    def error(self, m): print(m)


if __name__ == "__main__":
    main()
