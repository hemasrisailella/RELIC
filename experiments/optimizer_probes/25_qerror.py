#!/usr/bin/env python3
"""q-error of the three partial-rewrite forms against ACTUAL row counts.

Probe 19 reported estimates only (median 6.42 plain / 1.92 case / 1.00 guard) and we called
the smallest the worst. That is not a valid reading: all three forms return the SAME rows,
so the right metric is q-error against the true count. If the true count is near 1, the
guarded form (probe 19) is the most accurate of the three.

  python3 experiments/optimizer_probes/25_qerror.py --dataset enron
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json, math, argparse, statistics as st
HERE = os.path.dirname(os.path.abspath(__file__))
SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
from tsql_compat import nprefix


def qerr(est, act):
    """Symmetric q-error with a floor of 1 row on both sides."""
    e, a = max(float(est), 1.0), max(float(act), 1.0)
    return max(e, a) / min(e, a)


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--dataset", default="enron")
    a = ap.parse_args()
    recs = json.load(open(_loc(_OLD_HERE, f"mssql_guarded_{a.dataset}.json")))
    inst = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{a.dataset}.csv"), encoding="utf-8"))}
    con, cur = M.connect(inst[recs[0]["qid"]]["db"])
    out = []
    for i, r in enumerate(recs, 1):
        lit = r["regex"].replace("'", "''")
        sql = nprefix(f"SELECT COUNT_BIG(*) FROM {r['table']} "
                      f"WHERE REGEXP_LIKE({r['column']}, '{lit}')")
        try:
            cur.execute(sql); act = int(cur.fetchone()[0])
        except Exception as e:
            print(f"  {r['qid']} count error {str(e)[:60]}"); continue
        row = dict(qid=r["qid"], actual=act)
        for nm in ("plain", "case", "guard"):
            row[nm + "_est"] = r[nm + "_windex"]["est_rows"]
            row[nm + "_q"] = qerr(r[nm + "_windex"]["est_rows"], act)
        out.append(row)
        if i % 20 == 0:
            print(f"  {i}/{len(recs)} ...", flush=True)
    con.close()
    json.dump(out, open(_loc(_OLD_HERE, f"mssql_qerror_{a.dataset}.json"), "w"), indent=1)

    def geo(v): return math.exp(sum(math.log(x) for x in v) / len(v))
    print(f"\n==== {a.dataset}: q-error of the three forms, n={len(out)} ====")
    print(f"  actual rows: median {st.median([r['actual'] for r in out]):,.0f}  "
          f"min {min(r['actual'] for r in out):,}  max {max(r['actual'] for r in out):,}  "
          f"zero-row queries {sum(1 for r in out if r['actual']==0)}")
    print(f"\n  {'form':8} {'median est':>11} {'median q-error':>15} {'geo q-error':>12} {'most accurate':>14}")
    for nm in ("plain", "case", "guard"):
        best = sum(1 for r in out
                   if r[nm + "_q"] <= min(r[m + "_q"] for m in ("plain", "case", "guard")))
        print(f"  {nm:8} {st.median([r[nm+'_est'] for r in out]):11.2f} "
              f"{st.median([r[nm+'_q'] for r in out]):15.1f}x "
              f"{geo([r[nm+'_q'] for r in out]):11.1f}x {best:14}")
    nz = [r for r in out if r["actual"] > 0]
    if nz:
        print(f"\n  restricted to queries that actually match rows (n={len(nz)}):")
        for nm in ("plain", "case", "guard"):
            print(f"    {nm:8} median q-error {st.median([r[nm+'_q'] for r in nz]):8.1f}x   "
                  f"geo {geo([r[nm+'_q'] for r in nz]):8.1f}x")


if __name__ == "__main__":
    main()
