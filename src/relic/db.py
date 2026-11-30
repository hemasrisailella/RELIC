"""PostgreSQL EXPLAIN helpers for the reordering pass.

Everything here is *planning only* — `EXPLAIN` without `ANALYZE`, so no query is executed.
We deliberately read the optimizer's own estimates (Plan Rows) and its chosen access path,
i.e. we trust PostgreSQL's selectivity model and only use it to decide predicate order.
"""
try:
    import psycopg2
except ImportError:          # only the PostgreSQL engine needs it
    psycopg2 = None

# plan node types that mean "an index is being used" (vs a plain Seq Scan)
INDEX_NODES = {"Index Scan", "Index Only Scan", "Bitmap Index Scan", "Bitmap Heap Scan"}


def connect(**kw):
    """kw e.g. host/port/dbname/user/password. Returns an autocommit connection."""
    conn = psycopg2.connect(**kw)
    conn.autocommit = True
    return conn


def reltuples(conn, table):
    with conn.cursor() as cur:
        cur.execute("SELECT reltuples FROM pg_class WHERE oid = %s::regclass", (table,))
        row = cur.fetchone()
        return float(row[0]) if row else 0.0


def _explain_json(conn, sql):
    """Return the top plan dict of `EXPLAIN (FORMAT JSON) <sql>` (no execution)."""
    with conn.cursor() as cur:
        cur.execute("EXPLAIN (FORMAT JSON) " + sql)
        return cur.fetchone()[0][0]          # json col -> [ {..plan..} ]


def estimate_rows(conn, table, where):
    plan = _explain_json(conn, f"SELECT * FROM {table} WHERE {where}")
    return float(plan["Plan"]["Plan Rows"])


def estimate_selectivity(conn, table, where, ntuples=None):
    """Optimizer's estimated selectivity of `where` = est_rows / reltuples, in [0,1]."""
    n = reltuples(conn, table) if ntuples is None else ntuples
    if n <= 0:
        return 1.0
    return max(0.0, min(1.0, estimate_rows(conn, table, where) / n))


def _walk(node):
    yield node
    for child in node.get("Plans", []):
        yield from _walk(child)


def index_used(conn, table, where):
    """True iff the plan for `SELECT * FROM table WHERE where` uses any index scan node."""
    plan = _explain_json(conn, f"SELECT * FROM {table} WHERE {where}")
    return any(n.get("Node Type") in INDEX_NODES for n in _walk(plan["Plan"]))


def _features_of_plan(plan):
    nodes = list(_walk(plan["Plan"]))
    idx = any(n.get("Node Type") in INDEX_NODES for n in nodes)
    par = any(n.get("Node Type") in ("Gather", "Gather Merge")
              or int(n.get("Workers Planned", 0) or 0) > 0 for n in nodes)
    return {"index": idx, "parallel": par}


def plan_features(conn, table, where, select="*"):
    """One EXPLAIN -> {'index': bool, 'parallel': bool}. `parallel` is True if the plan has a
    Gather (i.e. workers) — wrapping such a plan in CASE risks losing that parallelism.
    `select` should match the real query's projection: a CASE stays parallel under an
    aggregate (`count(*)`) but can drop to serial under a row-returning `*` (the planner,
    blind to the CASE, over-estimates its output and avoids funnelling it through a Gather)."""
    return _features_of_plan(_explain_json(conn, f"SELECT {select} FROM {table} WHERE {where}"))


def plan_features_query(conn, query):
    """plan_features for a whole query rather than a WHERE clause — needed for the OFFSET 0
    subquery fence, which changes the query's shape and cannot be expressed as a WHERE."""
    return _features_of_plan(_explain_json(conn, query))


def total_cost(conn, table, where):
    """Optimizer's estimated total plan cost (for optional A/B of candidate orderings)."""
    plan = _explain_json(conn, f"SELECT * FROM {table} WHERE {where}")
    return float(plan["Plan"]["Total Cost"])
