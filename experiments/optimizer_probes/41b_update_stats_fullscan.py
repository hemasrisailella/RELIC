#!/usr/bin/env python3
"""Bring every statistics object on a target column to a full scan (the only state change of this step).

Reads optimizer_probes/stats_audit.json (40_stats_audit.py), keeps a copy as stats_audit_before.json,
and for every statistics object whose leading column is a target column and that sampled fewer rows than
the table holds, runs
    UPDATE STATISTICS <table> (<stat>) WITH FULLSCAN, PERSIST_SAMPLE_PERCENT = ON
(PERSIST_SAMPLE_PERCENT keeps 100% should an automatic update ever fire). Then re-runs the audit, so
stats_audit.json shows the new state. Without --apply it only prints the statements.
  python3 experiments/optimizer_probes/41b_update_stats_fullscan.py            # dry run
  python3 experiments/optimizer_probes/41b_update_stats_fullscan.py --apply"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, json, shutil, subprocess, time
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
import harness as M
import gate_features as G

apply = "--apply" in sys.argv
A = _loc(_OLD_HERE, "stats_audit.json")
audit = json.load(open(A))
todo = {}
for c in audit["columns"]:
    for s in c["stats"]:
        if s["rows_sampled"] < s["rows"]:
            todo.setdefault(c["dataset"], []).append((c["table"], s["name"], c["column"], s["rows_sampled"], s["rows"]))
for ds, L in todo.items():
    for t, s, col, rs, r in L:
        print(f"{ds:9} {t}.{col}: [{s}] sampled {rs:,}/{r:,} ({100 * rs / r:.1f}%)")
print(f"{sum(map(len, todo.values()))} statistics objects to bring to a full scan")
if not apply:
    print("dry run: pass --apply to execute"); sys.exit(0)
shutil.copy(A, _loc(_OLD_HERE, "stats_audit_before.json"))
log = []
for ds, L in todo.items():
    con, cur = M.connect(G.DB[ds])
    for t, s, col, rs, r in L:
        sql = f"UPDATE STATISTICS [{t}] ([{s}]) WITH FULLSCAN, PERSIST_SAMPLE_PERCENT = ON"
        t0 = time.time(); cur.execute(sql)
        while cur.nextset(): pass
        con.commit() if hasattr(con, "commit") else None
        log.append(dict(dataset=ds, table=t, stat=s, column=col, seconds=round(time.time() - t0, 1), sql=sql))
        print(f"  {ds}: {sql}  ({time.time() - t0:.1f}s)", flush=True)
    con.close()
json.dump(dict(applied=time.strftime("%F %T"), statements=log), open(_loc(_OLD_HERE, "stats_fullscan_applied.json"), "w"), indent=1)
subprocess.run([sys.executable, _loc(_OLD_HERE, "40_stats_audit.py")], check=True)
after = json.load(open(A))
left = [(c["dataset"], c["column"], s["name"]) for c in after["columns"] for s in c["stats"] if s["rows_sampled"] < s["rows"]]
print("STATS FULLSCAN DONE;", "every statistics object on a target column is a full scan" if not left else f"STILL SAMPLED: {left}")
