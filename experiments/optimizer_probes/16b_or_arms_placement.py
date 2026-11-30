#!/usr/bin/env python3
"""Does the inversion of Section 4.1 depend on how many arms the disjunctive prefilter has? Compile-only.

For every partial rewrite of the final campaign on a bounded-length (indexed) column whose prefilter
is one OR group of k LIKE arms -- Stage 1's unforced form P AND R as recorded in
overhead/uncapped/<ds>.csv (s1_query) -- compile both written orders,
    A: WHERE (P) AND (R)        B: WHERE (R) AND (P)        both WITH (INDEX(0)),
read the conjuncts of the compiled plan in evaluation order (plan_conjuncts.sequence()), and record
whether the regex is placed ahead of the OR group in A (inverted) and in B, by k. Also keeps, for
the shortest 2-arm query and for the paper's table example -- a query of our own on DBLP titles,
join.*(order|cost), converted by Stage 1 -- the
compiled predicate as SHOWPLAN prints it (ScalarString) in both orders, and for the latter the
estimates of the prefilter and of the residual alone.
  python3 experiments/optimizer_probes/16b_or_arms_placement.py   -> optimizer_probes/or_arms_placement.json"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver/optimizer_probes"  # where HERE pointed in the working tree
_OLD_SS = "sqlserver"  # where SS pointed in the working tree
_OLD_SS_UP1 = ""  # where SS_UP1 pointed in the working tree
import os, sys, csv, re, json, importlib.util, collections, time
HERE = os.path.dirname(os.path.abspath(__file__)); SS = os.path.dirname(HERE)
csv.field_size_limit(sys.maxsize)
import plan_conjuncts as P16                      # compile a statement, read its conjuncts in evaluation order
NS = P16.NS
DBS = {"dblp": "dblp", "dsb": "dsb_10gb", "enron": "enron", "imdb": "imdb", "tpcds": "tpc_ds_10gb", "tpch": "tpch_10gb", "us_acc": "us_acc"}
Q = re.compile(r"^select \* from (\S+) where (.*) AND (regexp_like\(.*\))$", re.S | re.I)


def arms(pre):
    inner = pre[1:-1] if pre.startswith("(") and pre.endswith(")") else pre
    depth, k = 0, 1
    for i, ch in enumerate(inner):
        if ch == "(": depth += 1
        elif ch == ")": depth -= 1
        elif depth == 0 and inner[i:i + 5] == " AND ": return 0
        elif depth == 0 and inner[i:i + 4] == " OR ": k += 1
    return k


def predicate_text(root):
    """ScalarString of every Predicate, deepest operator first (the evaluation order plan_conjuncts.sequence reads)."""
    out = []
    def walk(op):
        for el in op:
            for ch in el.findall(f"{NS}RelOp"): walk(ch)
        for el in op:
            p = el.find(f"{NS}Predicate")
            so = p.find(f"{NS}ScalarOperator") if p is not None else None
            if so is not None: out.append((op.get("PhysicalOp"), so.get("ScalarString")))
    walk(root.find(f".//{NS}QueryPlan/{NS}RelOp")); return out


rows = []
for ds, db in DBS.items():
    for r in csv.DictReader(open(_loc(_OLD_SS, "overhead", "uncapped", f"{ds}.csv"), encoding="utf-8")):
        if r["status"] != "partial": continue
        m = Q.match(r["s1_query"])
        if not m: continue
        k = arms(m.group(2).strip())
        if k >= 2: rows.append((ds, db, r["qid"], m.group(1), m.group(2).strip(), m.group(3), k))
print(f"{len(rows)} partial rewrites with a single OR-group prefilter", flush=True)
out, t0 = [], time.time()
for i, (ds, db, qid, tbl, pre, res, k) in enumerate(rows, 1):
    cur = P16.cursor(db); rec = dict(dataset=ds, qid=qid, arms=k, chars=len(pre) + len(res))
    try:
        ra = P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE ({pre}) AND ({res})")
        rb = P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE ({res}) AND ({pre})")
        a, b = P16.sequence(ra), P16.sequence(rb)
        rec.update(seq_a=a, seq_b=b, site=P16.site(ra), regex_first_a=a.index("regex") < a.index("or"),
                   regex_first_b=b.index("regex") < b.index("or"))
    except Exception as e:
        rec["error"] = str(e)[:160]
    out.append(rec)
    if i % 200 == 0: print(f"  {i}/{len(rows)} ({time.time() - t0:.0f}s)", flush=True)
ok = [r for r in out if "seq_a" in r]
by = collections.defaultdict(collections.Counter)
for r in ok:
    g = str(r["arms"]) if r["arms"] <= 4 else "5+"
    for key in (g, "all"):
        by[key]["n"] += 1; by[key]["regex first, written OR first (A)"] += r["regex_first_a"]
        by[key]["regex first, written regex first (B)"] += r["regex_first_b"]
        by[key]["same in both orders"] += r["seq_a"] == r["seq_b"]; by[key][f"site {r['site']}"] += 1
# the example: the shortest 2-arm query whose A and B both compile with the regex first, in the scan
two = sorted((r for r in ok if r["arms"] == 2 and r["regex_first_a"] and r["regex_first_b"]), key=lambda r: r["chars"])
ex = None
if two:
    e = two[0]; ds, db, qid, tbl, pre, res, k = next(x for x in rows if x[2] == e["qid"])
    cur = P16.cursor(db)
    ex = dict(qid=qid, table=tbl, prefilter=pre, residual=res,
              compiled_a=predicate_text(P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE ({pre}) AND ({res})")),
              compiled_b=predicate_text(P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE ({res}) AND ({pre})")))
def example_of(qid):
    ds, db, q, tbl, pre, res, k = next(x for x in rows if x[2] == qid); cur = P16.cursor(db)
    pa = P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE ({pre}) AND ({res})")
    pb = P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE ({res}) AND ({pre})")
    card = lambda w: float(P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE {w}").find(f".//{NS}StmtSimple").get("StatementEstRows"))
    cur.execute(f"SELECT COUNT_BIG(*) FROM {tbl}"); n = cur.fetchone()[0]
    return dict(qid=qid, table=tbl, rows=n, arms=k, prefilter=pre, residual=res, seq_a=P16.sequence(pa), seq_b=P16.sequence(pb),
                compiled_a=predicate_text(pa), compiled_b=predicate_text(pb), est_prefilter=card(pre), est_residual=card(res))
def own_example(db, tbl, col, pat):
    import sys as _s; _s.path[:0] = [_loc(_OLD_SS_UP1, "RELIC")]
    from relic import translate as _rt
    from relic.stage1_convert import Stage1Converter
    c = Stage1Converter(min_len=1, engine="sqlserver"); _rt.set_column_newline(True); _rt._ENGINE.set("sqlserver")
    cv = c.convert(f"select * from {tbl} where regexp_like({col},N'{pat}')"); m = Q.match(cv.naive_query)
    assert cv.status == "partial" and m, cv.status
    pre, res = m.group(2).strip(), m.group(3); cur = P16.cursor(db)
    pa = P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE ({pre}) AND ({res})")
    pb = P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE ({res}) AND ({pre})")
    card = lambda w: float(P16.showplan(cur, f"SELECT * FROM {tbl} WITH (INDEX(0)) WHERE {w}").find(f".//{NS}StmtSimple").get("StatementEstRows"))
    cur.execute(f"SELECT COUNT_BIG(*) FROM {tbl}"); n = cur.fetchone()[0]
    cur.execute(f"SELECT COUNT_BIG(*) FROM {tbl} WHERE {res}"); act = cur.fetchone()[0]
    return dict(db=db, table=tbl, column=col, pattern=pat, rows=n, actual=act, arms=arms(pre), prefilter=pre, residual=res,
                seq_a=P16.sequence(pa), seq_b=P16.sequence(pb), compiled_a=predicate_text(pa), compiled_b=predicate_text(pb),
                est_prefilter=card(pre), est_residual=card(res))
table_example = own_example("dblp", "dblp_large", "title", "join.*(order|cost)")
json.dump(dict(table_example=table_example, by_arms={k: dict(v) for k, v in sorted(by.items())}, errors=sum("error" in r for r in out), example=ex, rows=out),
          open(_loc(_OLD_HERE, "or_arms_placement.json"), "w"), indent=1)
for k, v in sorted(by.items()): print(k, dict(v))
print("errors", sum("error" in r for r in out)); print("example", json.dumps(ex, indent=1))
