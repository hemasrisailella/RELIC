#!/usr/bin/env python3
"""Stage 3's feature step re-timed without the sampled selectivity, for the overhead table.

The overhead run (overhead_stages.py, results in overhead/uncapped) timed overhead_stages.features(), which
includes the sampled selectivity: RE2 over the column's 5,000 sampled values. The gate no longer uses that
feature (modeling/gate_full.DROPPED). Per query this script compiles the original and the rewrite the
overhead run compiled (its saved Stage 2 output, the same assignment statements, SET SHOWPLAN_XML; the
compilations are not timed) and times the feature step twice on the same samples (data/gate/column_samples,
which the overhead run also used), one query at a time, one thread:
  features_full_s   overhead_stages.features() as run then, to check this run against the measured times
  features_nosel_s  the same without the sampled selectivity -- the step as the gate now runs it
The server carries full-scan statistics since 2026-11-28, so the plans compiled here can differ from the
overhead run's; the feature step only reads them.
  python3 experiments/overhead/time_features.py   -> data/overhead/features_nosel.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "sqlserver"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, glob, json, time, statistics as st
HERE = os.path.dirname(os.path.abspath(__file__)); PROJ = os.path.dirname(HERE)
pass
csv.field_size_limit(sys.maxsize)
import measure_stages as OS
import run_campaign as RC, harness as M, gate_features as G, relic.plan_digest as PD
from harness_statements import build_assign_any
from tsql_compat import nprefix
from build_pattern_library import analyze, complexity_of


def features_nosel(r, rx, status, mech, like_terms, xo, xw, prof, trif):
    """overhead_stages.features() without the sampled selectivity (the RE2 pass over the sample)."""
    f = {}
    a = analyze(rx)
    for k in ("length", "alternation_count", "charclass_count", "max_literal_run", "has_backref",
              "has_lookahead", "has_neg_class", "has_bounded_repeat", "anchored_start", "anchored_end"):
        f["lib_" + k] = float(a.get(k) or 0)
    f["lib_complexity_ord"] = {"simple": 0, "medium": 1, "complex": 2}.get(str(complexity_of(a, status)).lower(), 1)
    f["like_terms"] = float(like_terms); f["is_partial"] = 1.0 if status == "partial" else 0.0; f["mechanism"] = mech or "none"
    p = prof[f"{r['dataset']}.{r['table']}.{r['column']}"]
    for k in ("reltuples", "avg_len", "max_len", "alphabet", "char_entropy", "n_distinct", "null_frac"):
        f["col_" + k] = G._num(p.get(k))
    tf, ntri = trif; pt = set()
    for frag in G._literal_frags(rx): pt |= G._trigrams(frag)
    fr = [tf.get(t, 1.0 / ntri) for t in pt] or [1.0 / ntri]
    f["min_trigram_freq"], f["mean_trigram_freq"] = min(fr), sum(fr) / len(fr)
    f["n_pattern_trigrams"] = float(len(pt))
    f.update(PD.pair_features(PD.digest(xo), PD.digest(xw)))
    return f


prof = json.load(open(_loc(_OLD_PROJ, "modeling", "column_profiles_mss.json")))
rows, t_start = [], time.time()
for f_ in sorted(glob.glob(_loc(_OLD_HERE, "overhead", "uncapped", "*.csv"))):
    U = [r for r in csv.DictReader(open(f_, encoding="utf-8")) if r["status"] in ("complete", "partial") and not r["error"]]
    if not U: continue
    ds = U[0]["dataset"]; force = ds not in RC.INDEXED
    con, cur = M.connect(G.DB[ds]); types, samples, trifs = {}, {}, {}
    camp ={r["qid"]: r for r in csv.DictReader(open(_loc(_OLD_HERE, "campaign_final", f"{ds}.csv"), encoding="utf-8"))}
    for r in U:
        tbl, col, pat = r["table"], r["column"], camp[r["qid"]]["inst_regex"]; key = (ds, tbl, col)
        if key not in types:
            types[key] = M.get_coltypes(cur, tbl)
            s = [(x or "")[:G.MAXLEN] for x in G.sample_column(ds, tbl, col)]
            tri = {}
            for x in s:
                for t in G._trigrams(x): tri[t] = tri.get(t, 0) + 1
            samples[key] = s; trifs[key] = ({k: v / max(len(s), 1) for k, v in tri.items()}, max(len(s), 1))
        oq = f"select * from {tbl} where regexp_like({col},N'{pat.replace(chr(39), chr(39) * 2)}')"
        xo = OS.showplan(cur, nprefix(build_assign_any(oq, tbl, types[key], force)))
        xw = OS.showplan(cur, nprefix(build_assign_any(r["rewrite"], tbl, types[key], force)))
        lt = int(r["like_terms"])
        t0 = time.perf_counter(); OS.features(r, pat, r["status"], r["mechanism"], lt, xo, xw, prof, samples[key], trifs[key]); t_full = time.perf_counter() - t0
        t0 = time.perf_counter(); features_nosel(r, pat, r["status"], r["mechanism"], lt, xo, xw, prof, trifs[key]); t_nosel = time.perf_counter() - t0
        rows.append(dict(qid=r["qid"], dataset=ds, features_measured_s=float(r["s3_features_s"]), features_full_s=t_full, features_nosel_s=t_nosel))
    con.close()
    print(f"{ds}: {len(U)} queries  ({time.time() - t_start:.0f}s)", flush=True)


def dist(v):
    v = sorted(v); n = len(v); q = lambda p: v[min(n - 1, int(round(p * (n - 1))))]
    return dict(median=q(0.5), p95=q(0.95), p99=q(0.99), max=v[-1], total=sum(v))


summ = {k: dist([x[k] for x in rows]) for k in ("features_measured_s", "features_full_s", "features_nosel_s")}
json.dump(dict(n=len(rows), summary=summ, rows=rows), open(_loc(_OLD_HERE, "overhead", "features_nosel.json"), "w"))
for k, d in summ.items():
    print(f"{k:20} median {d['median']*1000:7.1f} ms  p95 {d['p95']*1000:7.1f}  p99 {d['p99']*1000:7.1f}  max {d['max']*1000:9.1f}  total {d['total']:7.1f} s")
