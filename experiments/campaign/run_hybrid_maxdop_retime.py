#!/usr/bin/env python3
"""MAXDOP 1 and 8 timings of the rewrites whose deployed form Stage 2's hybrid rule changes.

build_hybrid.py switches 1,870 partial rewrites from the OFFSET 0 fence to CASE using the
three forms' existing free-DOP timings. The campaign timed only the deployed form (then the
fence) at MAXDOP 1 and 8, so those two cells are re-timed here for the new form. The form is
rebuilt exactly as run_rw_warm.py built its fW_* forms (Stage 1's prefilter split from its
residual, force_case_where / force_offset0_query), wrapped in the campaign's assignment and
scan hint, and compared with the stored form statement (matches_stored_form). Each cell: one
discarded warm-up at that MAXDOP, then run_campaign.measure().


  python3 -u experiments/campaign/run_hybrid_maxdop_retime.py --datasets dsb,tpcds      # resumable -> results_hybrid_dop/
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, time, argparse, re, html
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(sys.maxsize)
import run_campaign as RC
import harness as M
from harness_statements import build_assign_any
from tsql_compat import nprefix
from relic import translate as _rt
from relic.stage1_convert import Stage1Converter
from relic.reorder import force_case_where, force_offset0_query

_rt.set_column_newline(True)          # as run_rw_warm.py built the forms
_rt._ENGINE.set("sqlserver")
CELL = ("s", "cpu", "dop", "par", "idx", "npr", "rows")
FIELDS = (["qid", "dataset", "regime", "mechanism", "matches_stored_form", "orig_rows", "error"]
          + [f"rw_dop{d}_{k}" for d in (1, 8) for k in CELL])
ST = re.compile(r'StatementText="([^"]*)"')


def stmt(x):
    m = ST.search(x or ""); t = html.unescape(m.group(1)) if m else (x or "")
    t = re.sub(r"^(DECLARE .*?;\s*)?SELECT .*? FROM ", "FROM ", t, flags=re.S | re.I)
    t = re.sub(r"\s+OPTION\s*\(MAXDOP \d+\)", "", t, flags=re.I)
    t = re.sub(r"\b(where|from|and|or|select|order by|offset|rows)\b", lambda m: m.group(1).upper(), t, flags=re.I)
    return " ".join(t.split()).rstrip(";")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets", required=True)
    ap.add_argument("--campaign", default=_loc(_OLD_HERE, "results_final"))
    ap.add_argument("--qids", default=_loc(_OLD_HERE, "hybrid_changed_qids.json"))
    ap.add_argument("--choice", default=_loc(_OLD_HERE, "hybrid_choice.json"))
    ap.add_argument("--out", default=_loc(_OLD_HERE, "results_hybrid_dop"))
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    changed = set(json.load(open(a.qids))); choice = json.load(open(a.choice))
    os.makedirs(os.path.join(a.out, "plans"), exist_ok=True)
    for ds in a.datasets.split(","):
        camp = {r["qid"]: r for r in csv.DictReader(open(os.path.join(a.campaign, f"{ds}.csv"), encoding="utf-8"))}
        inst = {r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_PROJ, "RELIC", "patterns", "instantiated", f"{ds}.csv"), encoding="utf-8"))}
        # the stored form statements, normalised (extracted once from results_final/plans):
        # hybrid_stored_forms.json
        stored = json.load(open(_loc(_OLD_HERE, "hybrid_stored_forms.json")))
        regime = "windex" if ds in RC.INDEXED else "woindex"
        path = os.path.join(a.out, f"{ds}.csv")
        done = {r["qid"] for r in csv.DictReader(open(path, encoding="utf-8"))} if os.path.exists(path) else set()
        todo = [q for q in camp if q in changed and q not in done]
        if a.limit:
            todo = todo[:a.limit]
        if not todo:
            print(f"{ds}: nothing to do"); continue
        con, cur = M.connect(inst[todo[0]]["db"])
        for knob in ("CE_FEEDBACK", "DOP_FEEDBACK", "MEMORY_GRANT_FEEDBACK_PERSISTENCE"):
            try: cur.execute(f"ALTER DATABASE SCOPED CONFIGURATION SET {knob} = OFF")
            except Exception: pass
        if regime == "windex":
            M.ensure_indexes(cur, ds, RC._L())
        s1 = Stage1Converter(min_len=1, engine="sqlserver")
        force, types, t0, n = (regime == "woindex"), {}, time.time(), 0
        fh = open(path, "a", newline="", encoding="utf-8"); ph = open(os.path.join(a.out, "plans", f"{ds}.jsonl"), "a")
        w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
        if not done:
            w.writeheader(); fh.flush()
        print(f"\n=== {ds} [{regime}] {len(todo)} queries ===", flush=True)
        try:
            for q in todo:
                cr = camp[q]; tbl, col, pat = cr["table"], cr["column"], cr["inst_regex"]
                mech = choice[q]["new"]
                rec = dict(qid=q, dataset=ds, regime=regime, mechanism=mech, orig_rows=cr["orig_rows"])
                plans = {}
                try:
                    if (tbl, col) not in types:
                        types[(tbl, col)] = M.get_coltypes(cur, tbl)
                    oq = f"select * from {tbl} where regexp_like({col},N'{pat.replace(chr(39), chr(39) * 2)}')"
                    c = s1.convert(oq); _rt._ENGINE.set("sqlserver")
                    body = (c.naive_query or "").split(" where ", 1)[-1]
                    mm = re.search(r"\bAND\s+REGEXP_LIKE\b", body, re.I)
                    pf, rx = body[:mm.start()].strip(), body[mm.start() + 4:].strip()
                    fq = {"case": f"select * from {tbl} where {force_case_where(pf, rx, engine='sqlserver')}",
                          "offset0": force_offset0_query(tbl, pf, rx, "*", "sqlserver"),
                          "plain": f"select * from {tbl} where {pf} AND {rx}"}[mech]
                    sql = nprefix(build_assign_any(fq, tbl, types[(tbl, col)], force))
                    key = {"case": "force_case", "offset0": "force_offset0", "plain": "force_naive"}[mech]
                    rec["matches_stored_form"] = str(stmt(sql) == stored.get(q, {}).get(key)).lower()
                    for dop in (1, 8):
                        qq = f"{sql.rstrip().rstrip(';')} OPTION (MAXDOP {dop});"
                        cur.execute("SET STATISTICS XML OFF"); cur.execute(qq)
                        while cur.nextset():
                            pass
                        m = RC.measure(cur, sql, dop)
                        plans[f"rw_dop{dop}"] = m.pop("xml", "")
                        for k in CELL:
                            rec[f"rw_dop{dop}_{k}"] = m.get(k)
                except Exception as e:
                    rec["error"] = str(e).split("SQL Server]")[-1][:90]
                w.writerow(rec); fh.flush()
                ph.write(json.dumps(dict(qid=q, dataset=ds, plans=plans)) + "\n"); ph.flush(); n += 1
                ok = rec.get("rw_dop1_rows") == int(cr["orig_rows"]) and rec.get("rw_dop8_rows") == int(cr["orig_rows"]) \
                    if not rec.get("error") else False
                print(f"  [{n}/{len(todo)}] {q:14} {mech:7} dop1 {rec.get('rw_dop1_s', '-')}s dop8 {rec.get('rw_dop8_s', '-')}s "
                      f"stored={rec.get('matches_stored_form')} rows_ok={ok}"
                      f"{' ERR ' + rec['error'] if rec.get('error') else ''}  ({time.time() - t0:.0f}s)", flush=True)
        finally:
            fh.close(); ph.close(); con.close()
        print(f"{ds}: {n} queries in {(time.time() - t0) / 60:.1f} min", flush=True)


if __name__ == "__main__":
    main()
