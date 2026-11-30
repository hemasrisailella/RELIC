#!/usr/bin/env python3

import os, re, sys, json, math, glob, time, argparse
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
PLAN_DIRS = [os.path.join(PROJ, "sqlserver", "plans_v2"),      # later dirs override,
             os.path.join(PROJ, "sqlserver", "plans_v3")]      # as in build_llm_v3.py
OUT = os.path.join(HERE, "plan_digest_mss.json")

NS = "{http://schemas.microsoft.com/sqlserver/2004/07/showplan}"

# ---- the allow-list -------------------------------------------------------------------
RELOP_ATTRS = ("PhysicalOp", "LogicalOp", "EstimateRows", "EstimatedRowsRead",
               "EstimatedTotalSubtreeCost", "TableCardinality", "Parallel",
               "EstimatedExecutionMode")
STMT_ATTRS = ("StatementSubTreeCost", "StatementEstRows", "StatementOptmLevel",
              "StatementOptmEarlyAbortReason")
# Warnings the optimizer raises at compile time. Spill / memory-grant warnings are
# runtime observations and are deliberately absent.
COMPILE_WARNINGS = ("PlanAffectingConvert", "NoJoinPredicate", "ColumnsWithNoStatistics",
                    "UnmatchedIndexes")
SCAN_OPS = ("Table Scan", "Clustered Index Scan", "Index Scan", "Index Seek",
            "Clustered Index Seek", "Columnstore Index Scan")
SEEK_OPS = ("Index Seek", "Clustered Index Seek")
LOOKUP_OPS = ("Key Lookup", "RID Lookup")


SUPERSEDED_PLAN_COLS = re.compile(
    r"^(orig|rw|opt|naive)_(cost|est_rows|filter_order|mishoisted|parallel|workers|"
    r"index_used|index_name|keeps_index|keeps_parallel|node|like_first)$|^parallel_gain$")
SUPERSEDED_OTHER = {"lib_num_like_branches"}

# Runtime element / attribute names. Used only to TEST the digest, never to build it.
RUNTIME_ELEMENTS = ("RunTimeInformation", "RunTimeCountersPerThread",
                    "RunTimePartitionSummary", "QueryTimeStats", "WaitStats", "Wait",
                    "ThreadStat", "ThreadReservation", "SpillToTempDb", "SpillOccurred",
                    "MemoryGrantWarning", "ExchangeSpillDetails", "SortSpillDetails",
                    "HashSpillDetails")
RUNTIME_ATTRS = ("GrantedMemory", "MaxUsedMemory", "GrantWaitTime", "RequestedMemory",
                 "RequiredMemory", "DesiredMemory", "MaxQueryMemory", "DegreeOfParallelism",
                 "UsedThreads", "ActualRows", "ActualElapsedms", "ActualCPUms",
                 "ElapsedTime", "CpuTime", "RetrievedFromCache")
LEAK_TOKENS = RUNTIME_ELEMENTS[:4] + ("WaitStats", "WaitTimeMs", "ActualRows",
               "ActualElapsedms", "ActualCPUms", "ActualLogicalReads", "ElapsedTime",
               "CpuTime", "GrantedMemory", "MaxUsedMemory", "UsedThreads", "SpillToTempDb")


def _f(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _g(x):
    """Compact number: 3 significant figures, no exponent for ordinary magnitudes."""
    if x is None:
        return "?"
    if x == 0:
        return "0"
    a = abs(x)
    if a >= 1e6 or a < 1e-3:
        return f"{x:.2e}"
    if a >= 100:
        return f"{x:,.0f}"
    return f"{x:.3g}"


_THREE_PART = re.compile(r"(?:\[[^\]]+\]\.){1,3}\[([^\]]+)\]")


def _short_pred(s, n=180):
    """Readable predicate: drop [db].[dbo].[table]. qualifiers, cap the length, and say how
    many LIKE terms an OR-of-LIKE carries rather than listing thousands of them."""
    s = _THREE_PART.sub(r"\1", s or "")
    s = re.sub(r"\s+", " ", s).strip()
    n_like = len(re.findall(r"\blike\b", s, flags=re.I))
    if len(s) > n:
        s = s[:n] + " ..."
    return s, n_like


def _pred_kind(s):
    low = (s or "").lower()
    return ("regex" if "regexp_like" in low else "") + ("like" if re.search(r"\blike\b", low) else "")


# ---- parsing ------------------------------------------------------------------------
def digest(xml):
    """Showplan XML -> structured digest (dict), reading only allow-listed fields."""
    if not xml or "<ShowPlanXML" not in xml:
        return None
    root = ET.fromstring(xml)
    # The first statement WITH a plan: a fresh SHOWPLAN_XML of a `DECLARE ...; SELECT ...`
    # batch lists the DECLARE first, and it has no QueryPlan.
    stmt = next((s for s in root.iter(f"{NS}StmtSimple")
                 if s.find(f"{NS}QueryPlan") is not None), None)
    if stmt is None:
        return None
    d = {k: stmt.get(k) for k in STMT_ATTRS if stmt.get(k) is not None}
    qp = stmt.find(f"{NS}QueryPlan")
    if qp is not None:
        hw = qp.find(f"{NS}OptimizerHardwareDependentProperties")
        if hw is not None and hw.get("EstimatedAvailableDegreeOfParallelism"):
            d["avail_dop"] = hw.get("EstimatedAvailableDegreeOfParallelism")
        mg = qp.find(f"{NS}MemoryGrantInfo")
        if mg is not None and mg.get("SerialDesiredMemory") is not None:
            d["desired_mem_kb"] = mg.get("SerialDesiredMemory")   # compile-time estimate
        w = qp.find(f"{NS}Warnings")
        if w is not None:
            d["warnings"] = sorted({c.tag.replace(NS, "") for c in w
                                    if c.tag.replace(NS, "") in COMPILE_WARNINGS})
    ops = []
    exprs = {}                       # Compute Scalar definitions: name -> (n_like, kind)

    def walk(elem, parent, depth):
        for ch in elem:
            tag = ch.tag.replace(NS, "")
            if tag in RUNTIME_ELEMENTS or tag in ("OutputList", "StatementSetOptions"):
                continue                                        # never visited
            if tag == "DefinedValues":
                # A Compute Scalar can define the expression a Filter then tests as
                # [ExprN]=(1) -- the CASE form puts the whole prefilter and the residual
                # regexp_like there. Keep definitions that contain a LIKE or regexp_like.
                for dv in ch.findall(f"{NS}DefinedValue"):
                    cr = dv.find(f"{NS}ColumnReference")
                    so = dv.find(f".//{NS}ScalarOperator")
                    txt = so.get("ScalarString") if so is not None else ""
                    kind = _pred_kind(txt)
                    if cr is not None and kind and parent is not None:
                        short, n_like = _short_pred(txt)
                        name = cr.get("Column")
                        exprs[name] = (n_like, kind)
                        ops[parent]["preds"].append(("expr", f"[{name}] = {short}", n_like, kind))
                continue
            if tag == "RelOp":
                op = {k: ch.get(k) for k in RELOP_ATTRS if ch.get(k) is not None}
                op["depth"], op["parent"], op["preds"] = depth, parent, []
                obj = ch.find(f"./*/{NS}Object")
                if obj is not None:
                    op["table"] = (obj.get("Table") or "").strip("[]")
                    if obj.get("Index"):
                        op["index"] = obj.get("Index").strip("[]")
                ops.append(op)
                walk(ch, len(ops) - 1, depth + 1)
            elif tag in ("Predicate", "SeekPredicates", "SeekPredicateNew"):
                if parent is not None:
                    so = ch.find(f".//{NS}ScalarOperator")
                    txt = so.get("ScalarString") if so is not None else ""
                    if tag == "Predicate":
                        # Classify and count on the FULL text, keep only an excerpt: an
                        # OR-of-LIKE predicate string can run to megabytes.
                        short, n_like = _short_pred(txt)
                        ops[parent]["preds"].append(("pred", short, n_like, _pred_kind(txt)))
                    elif not any(p[0] == "seek" for p in ops[parent]["preds"]):
                        cols = [c.get("Column") for c in ch.iter(f"{NS}ColumnReference")
                                if c.get("Column")]
                        ops[parent]["preds"].append(("seek", ",".join(dict.fromkeys(cols)),
                                                     0, ""))
                # do not descend: predicate subtrees hold no further operators here
            else:
                walk(ch, parent, depth)

    walk(qp if qp is not None else stmt, None, 0)
    # SQL Server defers a Compute Scalar's expression to the operator that references it,
    # so a predicate testing [ExprN] evaluates that definition: inherit its kind and LIKE
    # count (the definition itself is not counted again).
    for o in ops:
        new = []
        for rec in o["preds"]:
            if rec[0] == "pred" and not rec[3]:
                refs = [exprs[n] for n in re.findall(r"\[(Expr\d+)\]", rec[1]) if n in exprs]
                if refs:
                    rec = ("pred", rec[1], sum(r[0] for r in refs), "".join(sorted({r[1] for r in refs})))
            new.append(rec)
        o["preds"] = new
    d["ops"] = ops
    return d


def _site(d, kind):
    """Where the predicate of `kind` ('regex' or 'like') is evaluated, and the optimizer's
    estimated selectivity there. -> dict or None."""
    if not d:
        return None
    ops = d["ops"]
    has_exchange = any(o.get("PhysicalOp") == "Parallelism" for o in ops)
    for i, o in enumerate(ops):
        for k, _txt, _n, pk in o["preds"]:
            if k != "pred" or kind not in pk:
                continue
            phys = o.get("PhysicalOp", "")
            rows = _f(o.get("EstimateRows"))
            if phys in SEEK_OPS:
                # A seek has already narrowed the input, so rows READ is the seek's output;
                # the predicate's selectivity is relative to the whole table.
                inp = _f(o.get("TableCardinality")) or _f(o.get("EstimatedRowsRead"))
                where = "seek"
            elif phys in SCAN_OPS:
                inp = _f(o.get("EstimatedRowsRead")) or _f(o.get("TableCardinality"))
                where = "in-scan"
            else:
                kids = [c for c in ops if c["parent"] == i]
                inp = _f(kids[0].get("EstimateRows")) if kids else None
                where = "filter" if phys == "Filter" else phys.lower()
            parallel = o.get("Parallel") == "1"
            zone = ("parallel" if parallel else
                    "serial-above-exchange" if has_exchange else "serial")
            sel = (rows / inp) if (rows is not None and inp) else None
            return dict(op=phys, where=where, zone=zone, sel=sel, node=i)
    return None


# ---- rendering ----------------------------------------------------------------------
def render(d, max_ops=24):
    if not d:
        return "(no plan)"
    head = (f"est_cost={_g(_f(d.get('StatementSubTreeCost')))} "
            f"est_rows={_g(_f(d.get('StatementEstRows')))} "
            f"avail_dop={d.get('avail_dop', '?')} optimization={d.get('StatementOptmLevel', '?')}")
    if d.get("StatementOptmEarlyAbortReason"):
        head += f" early_abort={d['StatementOptmEarlyAbortReason']}"
    if d.get("desired_mem_kb") not in (None, "0"):
        head += f" desired_mem_kb={d['desired_mem_kb']}"
    if d.get("warnings"):
        head += " warnings=" + ",".join(d["warnings"])
    lines = [head]
    for o in d["ops"][:max_ops]:
        ind = "  " * (o["depth"] + 1)
        phys, logi = o.get("PhysicalOp", "?"), o.get("LogicalOp", "")
        name = phys if logi in ("", phys) else f"{phys} ({logi})"
        obj = f" [{o['table']}{'.' + o['index'] if o.get('index') else ''}]" if o.get("table") else ""
        rows = _f(o.get("EstimateRows"))
        read = _f(o.get("EstimatedRowsRead")) or (
            _f(o.get("TableCardinality")) if phys in SCAN_OPS else None)
        rr = f" of {_g(read)} read" if read is not None and phys in SCAN_OPS else ""
        flags = []
        if o.get("Parallel") == "1":
            flags.append("parallel")
        if o.get("EstimatedExecutionMode") == "Batch":
            flags.append("batch")
        lines.append(f"{ind}{name}{obj} rows={_g(rows)}{rr} "
                     f"cost={_g(_f(o.get('EstimatedTotalSubtreeCost')))}"
                     + (f" [{','.join(flags)}]" if flags else ""))
        for k, txt, n_like, _pk in o["preds"]:
            if k == "seek":
                lines.append(f"{ind}  seek on: {txt}")
            elif k == "expr":
                extra = f"  ({n_like} LIKE terms)" if n_like > 3 else ""
                lines.append(f"{ind}  computes: {txt}{extra}")
            else:
                extra = f"  ({n_like} LIKE terms)" if n_like > 3 else ""
                lines.append(f"{ind}  predicate: {txt}{extra}")
    if len(d["ops"]) > max_ops:
        lines.append(f"  ... {len(d['ops']) - max_ops} more operators")
    return "\n".join(lines)


def _access(d):
    if not d:
        return "?"
    leaf = [o.get("PhysicalOp") for o in d["ops"] if o.get("PhysicalOp") in SCAN_OPS]
    return "+".join(dict.fromkeys(leaf)) or "?"


def _par(d):
    return bool(d) and any(o.get("PhysicalOp") == "Parallelism" for o in d["ops"])


def diff_text(o, r):
    """One comparative line: the question the model answers is comparative."""
    so, sr = _site(o, "regex"), (_site(r, "like") or _site(r, "regex"))
    sr_res = _site(r, "regex")
    co, cr = _f((o or {}).get("StatementSubTreeCost")), _f((r or {}).get("StatementSubTreeCost"))
    parts = [f"access {_access(o)} -> {_access(r)}",
             f"parallel {'yes' if _par(o) else 'no'} -> {'yes' if _par(r) else 'no'}"]
    if so or sr:
        f = lambda s: f"{s['where']}/{s['zone']}" if s else "none"
        parts.append(f"predicate site {f(so)} -> {f(sr)}")
        g = lambda s: _g(s["sel"]) if s and s["sel"] is not None else "?"
        parts.append(f"est selectivity {g(so)} -> {g(sr)}")
    if sr_res:
        parts.append(f"rewrite keeps a residual regexp_like ({sr_res['where']}/{sr_res['zone']})")
    if co and cr:
        parts.append(f"est cost {_g(co)} -> {_g(cr)} (ratio {_g(co / cr)})")
    return "PLAN DIFF: " + "; ".join(parts)


# ---- numeric features for the tree model --------------------------------------------
def side_features(d, pre, main_kind):
    f = {}
    if not d:
        return f
    ops = d["ops"]
    phys = [o.get("PhysicalOp", "") for o in ops]
    f[pre + "n_ops"] = len(ops)
    f[pre + "parallel"] = int("Parallelism" in phys)
    f[pre + "seek"] = int(any(p in SEEK_OPS for p in phys))
    f[pre + "lookup"] = int(any(p in LOOKUP_OPS for p in phys))
    f[pre + "filter_op"] = int("Filter" in phys)
    f[pre + "batch"] = int(any(o.get("EstimatedExecutionMode") == "Batch" for o in ops))
    cost = _f(d.get("StatementSubTreeCost"))
    f[pre + "log_cost"] = math.log10(cost) if cost and cost > 0 else None
    f[pre + "avail_dop"] = _f(d.get("avail_dop"))
    m = _f(d.get("desired_mem_kb"))
    f[pre + "log_desired_mem"] = math.log1p(m) if m is not None else None
    read = sum(_f(o.get("EstimatedRowsRead")) or 0 for o in ops if o.get("PhysicalOp") in SCAN_OPS)
    card = max([_f(o.get("TableCardinality")) or 0 for o in ops] or [0])
    f[pre + "rows_read_frac"] = (read / card) if card else None
    s = _site(d, main_kind)
    f[pre + "site_in_scan"] = int(bool(s) and s["where"] == "in-scan")
    f[pre + "site_seek"] = int(bool(s) and s["where"] == "seek")
    f[pre + "site_filter"] = int(bool(s) and s["where"] == "filter")
    f[pre + "site_above_exchange"] = int(bool(s) and s["zone"] == "serial-above-exchange")
    f[pre + "est_sel"] = s["sel"] if s else None
    preds = [p for o in ops for p in o["preds"] if p[0] == "pred"]
    f[pre + "n_like_terms"] = sum(p[2] for p in preds)
    f[pre + "has_regex"] = int(any("regex" in p[3] for p in preds))
    f[pre + "n_warnings"] = len(d.get("warnings", []))
    return f


def pair_features(o, r):
    f = {}
    f.update(side_features(o, "pd_o_", "regex"))
    f.update(side_features(r, "pd_r_", "like"))
    lo, lr = f.get("pd_o_log_cost"), f.get("pd_r_log_cost")
    f["pd_log_cost_ratio"] = (lo - lr) if (lo is not None and lr is not None) else None
    so, sr = f.get("pd_o_est_sel"), f.get("pd_r_est_sel")
    f["pd_log_sel_ratio"] = (math.log10(so / sr) if so and sr else None)
    for k in ("parallel", "seek", "site_above_exchange", "rows_read_frac"):
        a, b = f.get("pd_o_" + k), f.get("pd_r_" + k)
        f["pd_delta_" + k] = (b - a) if (a is not None and b is not None) else None
    return f


# ---- leak tests ---------------------------------------------------------------------
_STRIP_ELEM = re.compile(r"<(%s)\b[^>]*?/>|<(%s)\b[^>]*>.*?</\2>"
                         % ("|".join(RUNTIME_ELEMENTS), "|".join(RUNTIME_ELEMENTS)), re.S)
_STRIP_ATTR = re.compile(r'\s(?:%s)="[^"]*"' % "|".join(RUNTIME_ATTRS))


def strip_runtime(xml):
    """Remove every runtime element and attribute. Used only by the invariance test."""
    prev = None
    while prev != xml:                     # nested runtime elements need several passes
        prev, xml = xml, _STRIP_ELEM.sub("", xml)
    return _STRIP_ATTR.sub("", xml)


def invariance_ok(xml, d=None):
    d = d if d is not None else digest(xml)
    return json.dumps(d, sort_keys=True) == json.dumps(digest(strip_runtime(xml)), sort_keys=True)


def leak_tokens(text):
    return [t for t in LEAK_TOKENS if t in text]


# ---- corpus build -------------------------------------------------------------------
def iter_plans():
    """(key, field, xml) for every non-empty plan, plans_v2 then plans_v3 (later wins)."""
    for pdir in PLAN_DIRS:
        for f in sorted(glob.glob(os.path.join(pdir, "*.jsonl"))):
            base = os.path.basename(f)[:-6]
            ds = base.replace("_windex", "").replace("_woindex", "")
            st = "windex" if base.endswith("_windex") else "woindex"
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        j = json.loads(line)
                    except Exception:
                        continue
                    for fld in ("orig_plan", "rw_plan", "opt_plan"):
                        v = j.get(fld) or ""
                        if v.strip():
                            yield f"{ds}|{st}|{j.get('qid')}", fld, v


def build():
    t0 = time.time()
    per, raw_len, n, bad_inv, bad_tok, errs = {}, {}, 0, [], [], 0
    for key, fld, xml in iter_plans():
        n += 1
        try:
            d = digest(xml)
        except ET.ParseError:
            errs += 1
            continue
        if not invariance_ok(xml, d):
            bad_inv.append((key, fld))
        per.setdefault(key, {})[fld] = d
        raw_len.setdefault(key, {})[fld] = len(xml)
        if n % 5000 == 0:
            print(f"  {n:,} plans parsed  {time.time() - t0:.0f}s", flush=True)
    out = {}
    for key, p in per.items():
        o = p.get("orig_plan")
        r = p.get("opt_plan") or p.get("rw_plan")            # the plan OF the Stage-2 query
        rk = "opt_plan" if p.get("opt_plan") else "rw_plan"
        ot, rt, dt = render(o), render(r), diff_text(o, r)
        for t in (ot, rt, dt):
            if leak_tokens(t):
                bad_tok.append((key, leak_tokens(t)))
        out[key] = dict(orig_text=ot, rw_text=rt, diff_text=dt,
                        features=pair_features(o, r),
                        raw_chars=dict(orig=raw_len[key].get("orig_plan", 0),
                                       rw=raw_len[key].get(rk, 0)))
    json.dump(out, open(OUT, "w"))
    print(f"\nplans parsed {n:,}  (parse errors {errs})  query pairs {len(out):,}  "
          f"{time.time() - t0:.0f}s")
    print(f"LEAK TEST 1 (invariance under stripping runtime data): "
          f"{n - errs - len(bad_inv):,}/{n - errs:,} identical")
    print(f"LEAK TEST 2 (runtime field names in rendered text):   {len(bad_tok)} pairs flagged")
    for k in (bad_inv[:5] + bad_tok[:5]):
        print("   ", k)
    import statistics as st
    raw = [v["raw_chars"]["orig"] + v["raw_chars"]["rw"] for v in out.values()]
    dig = [len(v["orig_text"]) + len(v["rw_text"]) + len(v["diff_text"]) for v in out.values()]
    q = lambda xs, p: sorted(xs)[min(len(xs) - 1, int(p * len(xs)))]
    print(f"\nchars per query (both plans):   raw p50 {q(raw, .5):,}  p99 {q(raw, .99):,}  "
          f"max {max(raw):,}")
    print(f"                                digest p50 {q(dig, .5):,}  p99 {q(dig, .99):,}  "
          f"max {max(dig):,}")
    print(f"wrote {OUT}")
    return 0 if not bad_inv and not bad_tok and not errs else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", type=int, default=0)
    a = ap.parse_args()
    if a.demo:
        out = json.load(open(OUT))
        for key in sorted(out)[:: max(1, len(out) // a.demo)][: a.demo]:
            v = out[key]
            print("=" * 100)
            print(f"{key}   raw plans: {v['raw_chars']['orig']:,} + {v['raw_chars']['rw']:,} chars"
                  f"  ->  digest {len(v['orig_text']) + len(v['rw_text']) + len(v['diff_text']):,}")
            print("ORIGINAL:\n" + v["orig_text"]); print("REWRITE:\n" + v["rw_text"])
            print(v["diff_text"])
        sys.exit(0)
    sys.exit(build())
