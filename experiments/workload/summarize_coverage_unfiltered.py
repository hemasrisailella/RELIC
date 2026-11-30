#!/usr/bin/env python3
"""Converter coverage over the unfiltered real-world regex corpus (Section 2).

8,013 regexes: 7,900 community regexes (HuggingFace), 103 from the Enron repository,
10 from the Web-pages repository (pattern_library/external_queries). Each is classified by
the converter as complete (exact LIKE form), partial (necessary-literal prefilter) or none.
Run under the semantics that matter: '.' matches a newline on PostgreSQL but not on SQL
Server, where it is exact only on a column known to hold no newline.

  python3 experiments/workload/summarize_coverage_unfiltered.py      # writes data/workload/coverage_unfiltered.json
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_ROOT = ""  # where ROOT pointed in the working tree
import os, sys, json, signal, collections
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
pass
from relic import translate as rt


class TO(Exception):
    pass


signal.signal(signal.SIGALRM, lambda *a: (_ for _ in ()).throw(TO()))


def classify(p):
    signal.setitimer(signal.ITIMER_REAL, 2.0)
    try:
        if rt.exact_like(p, "c"):            return "complete"
        if rt.necessary_prefilter(p, "c"):   return "partial"
        return "none"
    except TO:
        return "timeout"
    except Exception:
        return "declined"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


E = _loc(_OLD_ROOT, "pattern_library", "external_queries")
pats = ([json.loads(l)["regex"] for l in open(os.path.join(E, "hf_regex.jsonl"), errors="replace") if l.strip()]
        + [l.strip() for l in open(os.path.join(E, "repo_regexes_enron.txt")) if l.strip()]
        + [l.strip() for l in open(os.path.join(E, "repo_regexes_webpages.txt")) if l.strip()])
out = {}
for name, engine, newline in (("postgres", "postgres", True),
                              ("sqlserver, column may hold a newline", "sqlserver", True),
                              ("sqlserver, newline-free column", "sqlserver", False)):
    t1, t2 = rt._ENGINE.set(engine), rt._COL_NEWLINE.set(newline)
    try:
        c = collections.Counter(classify(p) for p in pats)
    finally:
        rt._ENGINE.reset(t1); rt._COL_NEWLINE.reset(t2)
    n = len(pats)
    pct = {k: 100 * v / n for k, v in c.items()}
    out[name] = dict(n=n, **{k: pct.get(k, 0.0) for k in ("complete", "partial", "none", "timeout", "declined")})
    print(f"{name:<38} n={n}  complete {pct.get('complete',0):5.1f}%  partial {pct.get('partial',0):5.1f}%  "
          f"none {pct.get('none',0):5.1f}%  other {pct.get('timeout',0)+pct.get('declined',0):4.1f}%  "
          f"usable {pct.get('complete',0)+pct.get('partial',0):5.1f}%")
json.dump(out, open(_loc(_OLD_ROOT, "paper", "scripts", "coverage_unfiltered.json"), "w"), indent=1)
