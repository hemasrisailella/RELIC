"""Run RELIC on one or more queries and print each decision.

  export RELIC_MSSQL_PASSWORD=...           # and RELIC_MSSQL_SERVER / RELIC_MSSQL_USER if not 127.0.0.1,1433 / sa
  python3 -m relic --database dblp "select * from dblp_large where regexp_like(title, N'join.*(order|cost)')"
  python3 -m relic --database dblp --file queries.sql        # one query per line
Run from src/ (or with src/ on PYTHONPATH).
"""
import argparse, sys
from .runner import Pipeline


def main():
    ap = argparse.ArgumentParser(prog="python3 -m relic", description=__doc__.split("\n")[0])
    ap.add_argument("query", nargs="*", help="a SELECT ... WHERE regexp_like(col, N'pattern') query")
    ap.add_argument("--database", required=True)
    ap.add_argument("--file", help="read queries from a file, one per line")
    ap.add_argument("--trees-only", action="store_true", help="do not load the language model; decide with the trees alone")
    ap.add_argument("--adapter", help="another Qwen3-32B adapter (default: the shipped models/gate/qwen3-32b-adapter)")
    a = ap.parse_args()
    queries = list(a.query) + ([l.strip() for l in open(a.file) if l.strip()] if a.file else [])
    if not queries:
        ap.error("give a query or --file")
    scorer = None
    if not a.trees_only:
        from .llm_scorer import DEFAULT_ADAPTER, unavailable
        adapter = a.adapter or DEFAULT_ADAPTER
        why = unavailable(adapter)
        if why is None:
            from .llm_scorer import QwenCardScorer
            scorer = QwenCardScorer(adapter=adapter)
        else:
            print(f"[relic] language model not loaded ({why}): Stage 4 uses the trees alone", file=sys.stderr)
    p = Pipeline(database=a.database, scorer=scorer)
    try:
        for q in queries:
            r = p.run(q)
            print(r.summary()); print()
    finally:
        p.close()


if __name__ == "__main__":
    sys.exit(main())
