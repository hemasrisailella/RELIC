# RELIC: How to Like Regular Expressions

RELIC takes a query that filters a string column with `REGEXP_LIKE` and, when the rewrite is possible and is predicted to
be faster, returns an equivalent query that filters with `LIKE` first. It runs in four stages, compiling queries
but never executing them.

1. **Query conversion**: the regex becomes either a
   *complete* `LIKE` rewrite, or a *partial* one, a `LIKE` prefilter kept in front of the original
   `REGEXP_LIKE`.
2. **Optimization**: Stage 2 orders the predicates and picks the execution form:
   unforced, `CASE`, or an `OFFSET 0` fence that forces the prefilter to be evaluated first.
3. **Plan generation and feature extraction**: both queries are compiled (`SET SHOWPLAN_XML`), their estimated plans
   are compacted, and the column is profiled.
4. **Speedup Prediction**: a strict cost rule, then a stacked classifier (XGBoost, plus Qwen3-32B), decides whether to run the rewrite or keep the original.

Everything was measured on Microsoft SQL Server 2025 RTM CU10 (17.0.5035.5).



## Requirements

- Python 3.10 and `pip install -r requirements.txt`
- Git LFS, for `data/large/` and the language model's adapter (`git lfs install && git lfs pull`), then once:
  `python3 experiments/setup/unpack_large_data.py`
- To run RELIC or any measurement: SQL Server 2025 CU10, Microsoft ODBC Driver 18 for SQL Server, and the
  datasets loaded as described in `docs/DATASETS.md`
- For Stage 4's language model: a CUDA GPU with at least 40 GB and `pip install -r requirements-gpu.txt`; the base
  model's weights are downloaded on first use (about 65 GB)

Credentials come from the environment: `RELIC_MSSQL_SERVER` (`host,port`, default `127.0.0.1,1433`),
`RELIC_MSSQL_USER` (default `sa`) and `RELIC_MSSQL_PASSWORD`. Alternatively, copy
`src/relic/config.example.ini` to `src/relic/config.ini`.

## Using RELIC

```bash
export RELIC_MSSQL_PASSWORD=...
cd src
python3 -m relic --database dblp "select * from dblp_large where regexp_like(title, N'join.*(order|cost)')"
```

On a
machine with a CUDA GPU and `requirements-gpu.txt` installed, `python3 -m relic` loads the language model and
prints:

```
decision = rewrite   (gate accepted (stack))
  1 convert  : status=partial
  2 optimize : form=case forced=True -- case (forces LIKE-first; keeps index=True parallel=True)
  3 features : 68 features; estimated cost ratio original/rewrite 2.48; LIKE terms 2
  4 gate     : stack -- P(not slower): trees 0.9997, language model 0.9999, stack 0.9978;
  chosen     : SELECT * FROM dblp_large WHERE CASE WHEN (((title LIKE N'%join%order%') OR (title LIKE N'%join%cost%'))) THEN (CASE WHEN (REGEXP_LIKE(title, N'join.*(order|cost)')) THEN 1 ELSE 0 END) ELSE 0 END = 1
```

Without a GPU or its libraries, or with `--trees-only`, Stage 4 runs on the trees alone, with the threshold fitted
for them on the same validation patterns, and says so:

```
[relic] language model not loaded (no CUDA GPU): Stage 4 uses the trees alone
decision = rewrite   (gate accepted (tree))
  ...
  4 gate     : tree -- P(not slower) from the trees alone 0.9996;
```

The trees alone are the fallback for machines without a GPU.

From Python:

```python
from relic.runner import Pipeline          # with src/ on sys.path
from relic.llm_scorer import QwenCardScorer
p = Pipeline(database="dblp", scorer=QwenCardScorer())   # scorer=None: the trees alone
r = p.run("select * from dblp_large where regexp_like(title, N'join.*(order|cost)')")
print(r.decision, r.chosen_query)          # "rewrite" or "keep_original", and the query to run
```

`--file queries.sql` reads one query per line. Each stage is logged to `relic_pipeline.log` in the working
directory (`RELIC_LOG` overrides it).