#!/usr/bin/env python3
"""Statistics audit, read-only (catalog views only, nothing executed against the data).

For every database of the workload: the automatic-statistics settings, and for every target
column the statistics objects that cover it as their leading column -- index or auto-created,
rows sampled against table rows (a full scan samples all), last update, modifications since,
histogram steps -- plus whether the column carries an index.

  python3 experiments/optimizer_probes/40_stats_audit.py   -> optimizer_probes/stats_audit.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
import os, sys, csv, json
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE); PROJ = os.path.dirname(SS)
pass
csv.field_size_limit(sys.maxsize)
import harness as M
import gate_features as G

out = {"databases": {}, "columns": []}
for ds, db in G.DB.items():
    cols = sorted({(r["table"], r["column"]) for r in csv.DictReader(open(_loc(_OLD_SS, "campaign_final", f"{ds}.csv"), encoding="utf-8"))})
    con, cur = M.connect(db)
    cur.execute("select is_auto_create_stats_on, is_auto_update_stats_on, is_auto_update_stats_async_on, compatibility_level "
                "from sys.databases where name = db_name()")
    a = cur.fetchone()
    out["databases"][ds] = dict(db=db, auto_create=bool(a[0]), auto_update=bool(a[1]), auto_update_async=bool(a[2]), compat=int(a[3]))
    for tbl, col in cols:
        cur.execute("""
            select s.name, s.auto_created, s.user_created, s.has_filter, s.no_recompute,
                   sp.rows, sp.rows_sampled, sp.steps, sp.modification_counter, convert(varchar(19), sp.last_updated, 120),
                   case when i.index_id is null then 0 else 1 end
            from sys.stats s
            join sys.stats_columns sc on sc.object_id = s.object_id and sc.stats_id = s.stats_id and sc.stats_column_id = 1
            join sys.columns c on c.object_id = s.object_id and c.column_id = sc.column_id
            cross apply sys.dm_db_stats_properties(s.object_id, s.stats_id) sp
            left join sys.indexes i on i.object_id = s.object_id and i.index_id = s.stats_id and i.name = s.name
            where s.object_id = object_id(?) and c.name = ?""", tbl, col)
        stats = [dict(name=r[0], auto_created=bool(r[1]), user_created=bool(r[2]), filtered=bool(r[3]), no_recompute=bool(r[4]),
                      rows=int(r[5] or 0), rows_sampled=int(r[6] or 0), steps=int(r[7] or 0), modifications=int(r[8] or 0),
                      last_updated=r[9], is_index=bool(r[10])) for r in cur.fetchall()]
        cur.execute("select t.name, c.max_length from sys.columns c join sys.types t on t.user_type_id = c.user_type_id "
                    "where c.object_id = object_id(?) and c.name = ?", tbl, col)
        ty = cur.fetchone()
        cur.execute("select count(*) from sys.index_columns ic join sys.columns c on c.object_id = ic.object_id and c.column_id = ic.column_id "
                    "where ic.object_id = object_id(?) and c.name = ? and ic.key_ordinal = 1", tbl, col)
        out["columns"].append(dict(dataset=ds, table=tbl, column=col, type=ty[0], max_length=int(ty[1]), indexed=cur.fetchone()[0] > 0, stats=stats))
    con.close()
json.dump(out, open(_loc(_OLD_HERE, "stats_audit.json"), "w"), indent=1)
for ds, d in out["databases"].items():
    print(f"{ds:9} auto_create={d['auto_create']} auto_update={d['auto_update']} async={d['auto_update_async']} compat={d['compat']}")
for c in out["columns"]:
    s = "; ".join(f"{x['name']}{' [index]' if x['is_index'] else ''}{' [auto]' if x['auto_created'] else ''} sampled {x['rows_sampled']}/{x['rows']}"
                  f" steps {x['steps']} mods {x['modifications']} upd {x['last_updated']}" for x in c["stats"]) or "NO STATISTICS"
    print(f"  {c['dataset']:9} {c['table']}.{c['column']} ({c['type']}{'' if c['max_length'] == -1 else '(' + str(c['max_length'] // 2) + ')'}"
          f"{', indexed' if c['indexed'] else ''}): {s}")
