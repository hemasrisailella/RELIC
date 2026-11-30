#!/usr/bin/env python3
"""The BLARE comparison on all 10,000 campaign queries.

Merges BLARE's two static decompositions (3-way, multi-way; SQL prefilters conjoined with the
original REGEXP_LIKE) from two sources:
  * the every-fifth sample (blare_sampled, 2,000): bW_* of the warm re-measurement, timed in
    the same session as RELIC's rewrite   -> RELIC_WARM (default data/campaign)
  * the other 8,000: run_blare_all.py, same code path, a later session
                                          -> results_blare_all/
and compares them with the originals (orig_free_s, RELIC_RESULTS, default data/campaign)
and RELIC's deployed rewrite (rwW_s, RELIC_WARM). Times floored at 1 ms as in analyze_warm.py.

Drift checks: (i) the 20 sampled queries per dataset that run_blare_all.py re-timed first
(recheck = true) against their earlier bW_* times; (ii) the new queries on which BLARE's 3-way
split extracts no literal ('direct' mode): there the 3-way statement IS the original query, so
its time against the campaign's orig_free_s measures how far the new session drifts.

  python3 experiments/baselines/summarize_blare.py   ->  data/baselines/blare_summary.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
import os, csv, json, math, sys, collections
HERE = os.path.dirname(os.path.abspath(__file__))
csv.field_size_limit(sys.maxsize)
F = 0.001
INDEXED = {"dblp", "dsb", "enron", "imdb", "tpcds", "tpch", "us_acc"}
DS = "bird dblp dsb enron imdb prosite tpcds tpch us_acc webpages".split()
RES = os.path.abspath(os.environ.get("RELIC_RESULTS", _loc(_OLD_HERE, "campaign_final")))
WARM = os.path.abspath(os.environ.get("RELIC_WARM", _loc(_OLD_HERE, "campaign_final")))


def num(x):
    try:
        v = float(x); return max(v, F) if v == v else None
    except Exception:
        return None


def gm(xs):
    xs = [x for x in xs if x]
    return math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else None


def rd(path):
    return {r["qid"]: r for r in csv.DictReader(open(path, encoding="utf-8"))}


def main():
    Q, recheck = [], []
    for ds in DS:
        camp = rd(os.path.join(RES, f"{ds}.csv"))
        warm = rd(os.path.join(WARM, f"{ds}.csv"))
        nd = _loc(_OLD_HERE, "results_blare_all", f"{ds}.csv")
        new = rd(nd)
        for q, r in camp.items():
            w = warm[q]
            if r.get("blare_sampled") == "true":
                src, b = "sample", w
                direct = r.get("blare3_mode") == "direct"
                if q in new:
                    assert new[q]["recheck"] == "true", q
                    n = new[q]
                    recheck.append(dict(ds=ds, qid=q, same=n["same_sql"] == "true",
                                        old3=num(w["bW_blare3_s"]), new3=num(n["bW_blare3_s"]),
                                        oldM=num(w["bW_blareM_s"]), newM=num(n["bW_blareM_s"])))
            else:
                src, b = "new", new[q]
                assert b["recheck"] == "false" and not b["error"], q
                direct = b["blare3_pred"] == ""
            Q.append(dict(ds=ds, qid=q, src=src, idx=ds in INDEXED, direct=direct, status=r["status"],
                          orig=num(r["orig_free_s"]), rw=num(w["rwW_s"]),
                          b3=num(b["bW_blare3_s"]), bM=num(b["bW_blareM_s"]),
                          rows=r["orig_rows"], r3=b["bW_blare3_rows"], rM=b["bW_blareM_rows"],
                          rrw=w["rwW_rows"], same=(b.get("same_sql") == "true") if src == "new" else None))
    assert len(Q) == 10000 and all(q["orig"] and q["rw"] and q["b3"] and q["bM"] for q in Q)

    def block(G):
        if not G:
            return dict(n=0)
        o = [q["orig"] for q in G]
        arms = {"relic": [q["rw"] for q in G], "blare3": [q["b3"] for q in G], "blareM": [q["bM"] for q in G],
                "blare_best": [min(q["b3"], q["bM"]) for q in G],
                # BLARE's bandit chooses among direct matching (in SQL: the original query) and the two
                # decompositions; the best of the three per query, in hindsight, bounds any such choice
                "blare_best3": [min(q["b3"], q["bM"], q["orig"]) for q in G]}
        bb = arms["blare_best"]
        return dict(n=len(G),
                    geo={k: gm([o[i] / v[i] for i in range(len(G))]) for k, v in arms.items()},
                    total={k: sum(v) for k, v in arms.items()}, orig_total=sum(o),
                    relic_faster_than_best=sum(1 for q in G if q["rw"] < min(q["b3"], q["bM"])),
                    blare_slower_than_orig={k: sum(1 for i in range(len(G)) if arms[k][i] > o[i])
                                            for k in ("blare3", "blareM", "blare_best")},
                    relic_slower_than_orig=sum(1 for q in G if q["rw"] > q["orig"]),
                    # per query, RELIC against the better of BLARE's two decompositions; within 10% is a tie
                    relic_over_best_geo=gm([bb[i] / G[i]["rw"] for i in range(len(G))]),
                    relic_faster_10=sum(1 for i in range(len(G)) if G[i]["rw"] < bb[i] / 1.1),
                    blare_faster_10=sum(1 for i in range(len(G)) if bb[i] < G[i]["rw"] / 1.1),
                    tie_10=sum(1 for i in range(len(G)) if bb[i] / 1.1 <= G[i]["rw"] <= bb[i] * 1.1))

    S = dict(n=len(Q),
             rows_agree=sum(1 for q in Q if q["r3"] == q["rows"] == q["rM"]),
             relic_rows_agree=sum(1 for q in Q if q["rrw"] == q["rows"]),
             same_sql_new=sum(1 for q in Q if q["same"]), new_n=sum(1 for q in Q if q["src"] == "new"))
    S["all"] = block(Q)
    S["complete"] = block([q for q in Q if q["status"] == "complete"])
    S["partial"] = block([q for q in Q if q["status"] == "partial"])
    S["direct"] = block([q for q in Q if q["direct"]])
    S["literal"] = block([q for q in Q if not q["direct"]])
    S["with index"] = block([q for q in Q if q["idx"]])
    S["no index"] = block([q for q in Q if not q["idx"]])
    S["sample"] = block([q for q in Q if q["src"] == "sample"])
    S["new"] = block([q for q in Q if q["src"] == "new"])
    S["by dataset"] = {ds: block([q for q in Q if q["ds"] == ds]) for ds in DS}

    # drift (i): 20 re-timed sampled queries per dataset, new / old time
    def drift(R, key_old, key_new):
        x = [r[key_new] / r[key_old] for r in R]
        return dict(n=len(x), geo_ratio=gm(x), median_ratio=sorted(x)[len(x) // 2],
                    within_10pct=sum(1 for v in x if 1 / 1.1 <= v <= 1.1),
                    within_25pct=sum(1 for v in x if 1 / 1.25 <= v <= 1.25))
    S["drift_recheck"] = {"all": dict(blare3=drift(recheck, "old3", "new3"), blareM=drift(recheck, "oldM", "newM")),
                          "total_old": sum(r["old3"] + r["oldM"] for r in recheck),
                          "total_new": sum(r["new3"] + r["newM"] for r in recheck),
                          "by dataset": {ds: drift([r for r in recheck if r["ds"] == ds], "old3", "new3") for ds in DS}}
    # drift (ii): new direct-mode queries, original statement re-timed vs the campaign's original
    D = [q for q in Q if q["src"] == "new" and q["direct"]]
    S["drift_direct_new"] = dict(n=len(D), geo_orig_over_new=gm([q["orig"] / q["b3"] for q in D]),
                                 total_orig=sum(q["orig"] for q in D), total_new=sum(q["b3"] for q in D),
                                 by_dataset={ds: gm([q["orig"] / q["b3"] for q in D if q["ds"] == ds]) for ds in DS})
    out = _loc(_OLD_HERE, "blare_all_summary.json")
    json.dump(S, open(out, "w"), indent=1)

    f = lambda v: "-" if v is None else f"{v:.2f}"
    print(f"n={S['n']}  BLARE rows agree={S['rows_agree']}  RELIC rows agree={S['relic_rows_agree']}  "
          f"same_sql (new)={S['same_sql_new']}/{S['new_n']}")
    for g in ("all", "direct", "literal", "with index", "no index", "sample", "new"):
        b = S[g]
        print(f"  {g:10} n={b['n']:5}  geo relic {f(b['geo']['relic'])}  3way {f(b['geo']['blare3'])}  "
              f"multi {f(b['geo']['blareM'])}  best {f(b['geo']['blare_best'])}   total orig {b['orig_total']:.0f}  "
              f"relic {b['total']['relic']:.0f}  3way {b['total']['blare3']:.0f}  multi {b['total']['blareM']:.0f}  "
              f"best {b['total']['blare_best']:.0f}  relic<best {b['relic_faster_than_best']}")
    for ds in DS:
        b = S["by dataset"][ds]
        print(f"     {ds:9} relic {f(b['geo']['relic'])}  3way {f(b['geo']['blare3'])}  multi {f(b['geo']['blareM'])}")
    d = S["drift_recheck"]
    print(f"  drift recheck n={d['all']['blare3']['n']}: 3way new/old geo {f(d['all']['blare3']['geo_ratio'])} "
          f"(within 10% {d['all']['blare3']['within_10pct']}, 25% {d['all']['blare3']['within_25pct']}); "
          f"multi {f(d['all']['blareM']['geo_ratio'])}; totals old {d['total_old']:.1f} new {d['total_new']:.1f}")
    print("     by dataset (3way):", {k: f(v["geo_ratio"]) for k, v in d["by dataset"].items()})
    dd = S["drift_direct_new"]
    print(f"  drift direct-mode new n={dd['n']}: orig/new geo {f(dd['geo_orig_over_new'])}  totals orig "
          f"{dd['total_orig']:.0f} new {dd['total_new']:.0f}")
    print("     by dataset:", {k: f(v) for k, v in dd["by_dataset"].items()})
    print("wrote", out)


if __name__ == "__main__":
    main()
