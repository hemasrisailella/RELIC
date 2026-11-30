#!/usr/bin/env python3
"""Where Stage 1's bounds bind, and why ExactLike declines (main.tex Sections 3.4 and 6.1,
Theorem thm:complete; main_12p.tex "Bounds" and "Coverage").

For the workload (every instantiated pattern of the 10,000 measured queries), the library, and
the raw corpora (convertibility_raw.load(), restricted to the patterns SQL Server accepts:
neither tsql_compat nor the engine itself rejects them, as recorded in
convertibility_raw_records.jsonl), on the SQL Server engine:

  * ExactLike's outcome: exact, or the first condition of thm:complete it fails --
      pre:*        line 1 cannot rewrite the pattern (or Python's parser cannot read it)
      F:<node>     outside the fragment: the first node Paths cannot map
      cap:paths    N(R^) > 10,000; `decisive` when the pattern is otherwise in the fragment
      empty        Lambda(R) is empty
      cap:length   a LIKE pattern over 4,000 characters
  * the branch split: whether its 4,096-alternative cap or its 2,000-evaluation budget binds,
    and the most evaluations a finished split used
  * the 4 s budget: Stage 1's own _classify, whose budget can no longer be swallowed
    (stage1_convert._BudgetExceeded)
Every call runs under a 4 s alarm raised as a BaseException, so no `except Exception` inside
the converter can swallow it.

  nice -n 19 python3 experiments/workload/census_stage1_bounds.py   ->  stage1_bounds_census.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "RELIC/patterns"  # where HERE pointed in the working tree
_OLD_PROJ = ""  # where PROJ pointed in the working tree
import os, sys, csv, json, glob, signal, collections
HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(os.path.dirname(HERE))
pass
csv.field_size_limit(sys.maxsize)
from sre_constants import MAXREPEAT
from relic import translate as T
from relic.stage1_convert import _classify
from tsql_compat import unsupported_reason
import measure_converter_coverage as CR

CAP = T.MAX_LIKE_BRANCHES


class _Alarm(BaseException):
    pass


def budget(fn, *a, secs=4.0):
    def h(s, f):
        raise _Alarm()
    prev = signal.signal(signal.SIGALRM, h)
    signal.setitimer(signal.ITIMER_REAL, secs)
    try:
        return fn(*a)
    except _Alarm:
        return "TIMEOUT"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev)


def obstacle(toks):
    """The first node _distribute cannot map (mirrors its failure branches), or None."""
    for op, arg in toks:
        k = T._opname(op)
        if k in ("LITERAL", "ANY"):
            continue
        if k == "AT":
            if T._opname(arg) in ("AT_BEGINNING", "AT_BEGINNING_STRING", "AT_END", "AT_END_STRING"):
                continue
            return "F:boundary"
        if k == "IN":
            spec = T._class_spec(arg)
            if spec is None:
                return "F:class"
            if T._like_class(*spec) is None:
                return "F:bracket"
            continue
        if k in ("MAX_REPEAT", "MIN_REPEAT"):
            mn, mx, sub = arg
            if mx == MAXREPEAT:
                if T._is_any(sub):
                    if T.dot_is_exact() or any(x == "ALL" for _, x in list(sub)):
                        continue
                    return "F:unbounded-dot"
                return "F:unbounded-repeat"
            r = obstacle(list(sub))
            if r:
                return r
            continue
        if k == "SUBPATTERN":
            r = obstacle(list(arg[-1]))
            if r:
                return r
            continue
        if k == "BRANCH":
            for b in arg[1]:
                r = obstacle(list(b))
                if r:
                    return r
            continue
        return "F:" + k.lower()
    return None


def exact_outcome(p):
    """(outcome, N, decisive) for ExactLike on p, in the order exact_like tests."""
    if T._declined(p):
        return "pre:declined", None, False
    try:
        toks = T._parse(p)
    except T._Unfoldable:
        return "pre:fold", None, False
    except T._NoMultiline:
        return "pre:lines", None, False
    except Exception:
        return "pre:syntax", None, False
    n = T._path_count(toks, CAP)
    ob = obstacle(toks)
    if n > CAP:
        return "cap:paths", n, ob is None
    paths, ok = T._distribute(toks)
    if not ok:
        return ob or "F:unknown", n, False
    if not paths:
        return "empty", n, False
    return ("exact" if T.exact_like(p, "c") is not None else "cap:length"), n, False


def split_outcome(p):
    _fl, body, flag = T._lead_flags(p)
    body = T._scope_flags(body)
    if body is None or "\\Q" in body or T._has_backref(body):
        return "n/a", 0
    out, stack, work = [], [body], [0]
    while stack:
        pat = stack.pop()
        try:
            sp = T._choose_split(pat, 1, work, flag)
        except T._SplitBudget:
            return "cap:work", work[0]
        if sp is None:
            out.append(pat)
        else:
            stack.extend(reversed(sp))
        if len(out) + len(stack) > 4096:
            return "cap:alternatives", work[0]
    return "ok", work[0]


def stage1(p):
    try:
        _classify(p, "c", 1, "sqlserver")
        return "ok"
    except TimeoutError:
        return "timeout"
    except Exception:
        return "error"


def census(pats, weight):
    c = collections.Counter(); reasons = collections.Counter()
    max_n = max_work = 0
    for p in pats:
        w = weight.get(p, 1)
        e = budget(exact_outcome, p)
        out, n, decisive = e if isinstance(e, tuple) else (e, None, False)
        reasons[out] += w
        if out == "exact":
            max_n = max(max_n, n)
        if out == "cap:paths":
            c["paths_exceeded"] += w
            c["paths_decisive"] += w * decisive
        if out == "cap:length":
            c["length"] += w
        s = budget(split_outcome, p)
        so, work = s if isinstance(s, tuple) else (s, 0)
        if so in ("cap:work", "cap:alternatives"):
            c["split_" + so[4:]] += w
        if so == "ok":
            max_work = max(max_work, work)
        if stage1(p) == "timeout":
            c["timeout_4s"] += w
    return dict(n=len(pats), weighted=sum(weight.get(p, 1) for p in pats), exact=dict(reasons),
                max_paths_exact=max_n, max_split_work=max_work,
                **{k: c[k] for k in ("paths_exceeded", "paths_decisive", "length", "split_work",
                                     "split_alternatives", "timeout_4s")})


def main():
    T.set_column_newline(True)
    tok = T._ENGINE.set("sqlserver")
    nq = collections.Counter()
    for f in sorted(glob.glob(_loc(_OLD_PROJ, "sqlserver", "campaign_final", "*.csv"))):
        for r in csv.DictReader(open(f, encoding="utf-8")):
            nq[r["inst_regex"]] += 1
    lib = sorted({r["regex"] for r in csv.DictReader(open(_loc(_OLD_PROJ, "pattern_library",
                                                                       "pattern_library_v2.csv"), encoding="utf-8"))})
    srcs = CR.load()
    rejected = set()
    for line in open(_loc(_OLD_HERE, "convertibility_raw_records.jsonl")):
        r = json.loads(line)
        if r["engine_accepts"] is False:
            rejected.add(srcs[r["source"]][r["i"] - 1])
    raw_all = sorted({p for ps in srcs.values() for p in ps if p})
    raw = [p for p in raw_all if not unsupported_reason(p) and p not in rejected]
    out = dict(cap=CAP, split_alternatives_cap=4096, split_work_cap=T._SPLIT_WORK_CAP,
               length_cap=T._LIKE_MAX,
               workload=census(sorted(nq), nq), library=census(lib, {}),
               raw_accepted=dict(census(raw, {}), raw_entries=sum(len(v) for v in srcs.values()),
                                 raw_distinct=len(raw_all)))
    T._ENGINE.reset(tok)
    json.dump(out, open(_loc(_OLD_HERE, "stage1_bounds_census.json"), "w"), indent=1)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
