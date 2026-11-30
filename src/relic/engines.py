
from __future__ import annotations
import os, re, sys
from abc import ABC, abstractmethod

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Engine(ABC):
    """What Stages 2 and 3 need (measure: the timing harness). `conn` is whatever connect() returned."""
    name = "base"
    #: identifier quoting, used when building probe SQL
    q = staticmethod(lambda s: s)

    @abstractmethod
    def connect(self, database: str): ...
    @abstractmethod
    def close(self, conn): ...
    @abstractmethod
    def reltuples(self, conn, table: str) -> float: ...
    @abstractmethod
    def plan(self, conn, query: str) -> dict:
        """ESTIMATE-only plan: cost, est_rows, index, parallel, node, order, text."""
    @abstractmethod
    def estimate_rows(self, conn, table: str, where: str) -> float: ...
    @abstractmethod
    def sample_column(self, conn, table: str, col: str, n: int) -> list: ...
    @abstractmethod
    def regex_hits(self, conn, table: str, col: str, pattern: str, n: int) -> int: ...
    @abstractmethod
    def index_state(self, conn, table: str, col: str) -> str: ...
    @abstractmethod
    def measure(self, conn, query: str, cold: bool) -> tuple:
        """Execute for real. Returns (elapsed_ms, actual_rows). Rows are NOT shipped."""
    def cold_reset(self, log=None) -> bool:
        """Out-of-connection cache reset, if the engine needs one. Default: nothing."""
        return False
    def needs_reconnect_after_cold(self) -> bool:
        return False

    # --- the shape predicate_reorder.reorder expects of its `db` provider ---------
    def plan_features(self, conn, table, where, select="*"):
        p = self.plan(conn, f"SELECT {select} FROM {self.q(table)} WHERE {where}")
        return {"index": p["index"], "parallel": p["parallel"], "cost": p["cost"]}

    def plan_features_query(self, conn, query):
        p = self.plan(conn, query)
        return {"index": p["index"], "parallel": p["parallel"], "cost": p["cost"]}

    def estimate_selectivity(self, conn, table, where, ntuples=None) -> float:
        n = ntuples if ntuples else self.reltuples(conn, table)
        if not n or n <= 0:
            return 1.0
        return max(0.0, min(1.0, self.estimate_rows(conn, table, where) / float(n)))


# --------------------------------------------------------------------------- PostgreSQL
class PostgresEngine(Engine):
    name = "postgres"
    q = staticmethod(lambda s: '"%s"' % s.replace('"', '""'))

    def __init__(self, creds: dict):
        self.creds = creds
        from . import db as _pgdb                            # package-local
        self._db = _pgdb

    def connect(self, database):
        return self._db.connect(host=self.creds["host"], dbname=database,
                                user=self.creds["user"], password=self.creds["password"],
                                port=int(self.creds["port"]))

    def close(self, conn):
        try:
            conn.close()
        except Exception:
            pass

    def reltuples(self, conn, table):
        try:
            return float(self._db.reltuples(conn, table))
        except Exception:
            conn.rollback(); return 0.0

    def _explain_text(self, conn, query):
        try:
            with conn.cursor() as cur:
                cur.execute("EXPLAIN " + query)
                return "\n".join(str(r[0]) for r in cur.fetchall())
        except Exception as e:
            conn.rollback(); return f"plan_error: {e}"

    def plan(self, conn, query):
        p = self._db._explain_json(conn, query)
        nodes = list(self._db._walk(p["Plan"]))
        return {"cost": float(p["Plan"]["Total Cost"]),
                "est_rows": float(p["Plan"]["Plan Rows"]),
                "index": any(n.get("Node Type") in self._db.INDEX_NODES for n in nodes),
                "parallel": any(n.get("Node Type") in ("Gather", "Gather Merge") for n in nodes),
                "workers": max([int(n.get("Workers Planned", 0) or 0) for n in nodes] or [0]),
                "node": _pg_scan_node(nodes),
                "order": _pg_eval_order(nodes),
                "text": self._explain_text(conn, query)}

    def estimate_rows(self, conn, table, where):
        try:
            return float(self._db.estimate_rows(conn, table, where))
        except Exception:
            conn.rollback(); return 0.0

    def sample_column(self, conn, table, col, n):
        """TABLESAMPLE SYSTEM + ::text, matching the PostgreSQL feature builder exactly:
        a plain LIMIT takes the first n rows in PHYSICAL order, which is a biased sample
        on a clustered table, and sample_regex_sel is a top-ranked feature."""
        rel = self.reltuples(conn, table) or 1
        pct = min(100.0, max(0.05, n * 500.0 / max(rel, 1)))
        vals = []
        try:
            with conn.cursor() as cur:
                try:
                    cur.execute(f"SELECT ({col})::text FROM {table} TABLESAMPLE SYSTEM ({pct}) "
                                f"WHERE {col} IS NOT NULL LIMIT {n}")
                    vals = [r[0] for r in cur.fetchall()]
                except Exception:
                    conn.rollback(); vals = []
                if len(vals) < min(n, 1000):
                    conn.rollback()
                    cur.execute(f"SELECT ({col})::text FROM {table} "
                                f"WHERE {col} IS NOT NULL LIMIT {n}")
                    vals = [r[0] for r in cur.fetchall()]
        except Exception:
            conn.rollback(); return []
        return [v for v in vals if isinstance(v, str)]

    def regex_hits(self, conn, table, col, pattern, n):
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM (SELECT 1 FROM %s WHERE %s IS NOT NULL "
                            "AND regexp_like(%s, %%s) LIMIT %%s) z" % (table, col, col),
                            (pattern, n))
                return int(cur.fetchone()[0])
        except Exception:
            conn.rollback(); return 0

    _TRGM = """
        SELECT 1 FROM pg_index i
          JOIN pg_class ic ON ic.oid=i.indexrelid
          JOIN pg_class tc ON tc.oid=i.indrelid
          JOIN pg_am    am ON am.oid=ic.relam
          JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=ANY(i.indkey)
          JOIN pg_opclass  oc ON oc.oid=ANY(i.indclass)
         WHERE tc.relname=%s AND a.attname=%s AND am.amname IN ('gin','gist')
           AND oc.opcname IN ('gin_trgm_ops','gist_trgm_ops') LIMIT 1"""

    def index_state(self, conn, table, col):
        """windex iff a TRIGRAM index covers the column -- the training set's meaning.
        A btree cannot serve LIKE '%x%', so counting one would tell the model (and the
        LLM card) that a trigram access path exists when none does."""
        try:
            with conn.cursor() as cur:
                cur.execute(self._TRGM, (table, col))
                return "windex" if cur.fetchone() else "woindex"
        except Exception:
            conn.rollback(); return "woindex"

    def measure(self, conn, query, cold=False):
        with conn.cursor() as cur:
            cur.execute("EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query)
            p = cur.fetchone()[0][0]
        return p["Execution Time"], p["Plan"].get("Actual Rows")

    def cold_reset(self, log=None):
        raise NotImplementedError("PostgreSQL cold runs restart the service; RELIC only compiles")

    def needs_reconnect_after_cold(self):
        return True          # the service restart drops every connection


def _pg_scan_node(nodes):
    for n in nodes:
        t = n.get("Node Type") or ""
        if "Scan" in t or t in ("Gather", "Gather Merge"):
            return t
    return nodes[0].get("Node Type") if nodes else ""


def _pg_eval_order(nodes):
    types = [n.get("Node Type") for n in nodes]
    if "Subquery Scan" in types:
        return "forced-fence"
    f = ic = None
    for n in nodes:
        f = f or n.get("Filter")
        ic = ic or n.get("Index Cond") or n.get("Recheck Cond")
    if f and f.upper().strip().startswith("CASE"):
        return "forced-case"
    if ic:
        return "index-first"
    if not f:
        return "no-filter"
    fu = f.upper()
    pr, pl = fu.find("REGEXP_LIKE"), fu.find("~~")
    if pr == -1:
        return "LIKE-first" if pl != -1 else "no-predicate"
    if pl == -1:
        return "REGEX-only"
    return "LIKE-first" if pl < pr else "REGEX-first"


# ---------------------------------------------------------------------------- SQL Server
class SQLServerEngine(Engine):
    name = "sqlserver"
    q = staticmethod(lambda s: "[%s]" % s.replace("]", "]]"))

    def __init__(self, creds: dict):
        self.creds = creds
        from . import mssql as M                   # package-local, see relic/mssql.py
        self.M = M
        self._coltypes = {}

    def connect(self, database):
        # pass self.creds: without them mssql.connection_string falls back to its default
        # with an EMPTY password, and the connection fails with "Login failed for user 'sa'"
        conn, cur = self.M.connect(database, self.creds)
        return _MSSConn(conn, cur)

    @staticmethod
    def _cur(conn):
        return conn.cur

    def close(self, conn):
        conn.close()

    def reltuples(self, conn, table):
        try:
            v = self.M.table_rows(self._cur(conn), table)
            return float(v) if v != "" else 0.0
        except Exception:
            return 0.0

    def _showplan(self, conn, query):
        """Estimated plan XML -- SHOWPLAN_XML compiles but does NOT execute."""
        cur = self._cur(conn)
        cur.execute("SET SHOWPLAN_XML ON")
        try:
            cur.execute(query)
            xml = ""
            while True:
                if cur.description:
                    for r in cur.fetchall():
                        if r and r[0]:
                            xml += str(r[0])
                if not cur.nextset():
                    break
            return xml
        finally:
            cur.execute("SET SHOWPLAN_XML OFF")

    def plan(self, conn, query):
        xml = self._showplan(conn, query)
        cost = re.search(r'StatementSubTreeCost="([\d.eE+-]+)"', xml)
        rel = re.search(r'<RelOp[^>]*PhysicalOp="([^"]+)"[^>]*EstimateRows="([\d.eE+-]+)"', xml)
        dop = re.search(r'DegreeOfParallelism="(\d+)"', xml)
        ops = re.findall(r'PhysicalOp="([^"]+)"', xml)
        idx = any(o in ("Index Seek", "Index Scan", "Clustered Index Seek",
                        "Key Lookup") for o in ops)
        # A plan is PARALLEL only if it actually contains an exchange. DegreeOfParallelism
        # is the DOP the plan was COMPILED for and is reported even when the plan has no
        # Parallelism operator at all, so testing it says nothing about whether the query
        # runs parallel. Measured on tpch part.p_name: the plain form is
        # "Parallelism > Table Scan" while the OFFSET-fenced form is
        # "Filter > Top > Compute Scalar > Table Scan" -- the exchange is gone, the residual
        # has been relocated into the serial zone -- yet BOTH report DegreeOfParallelism=8.
        # With the old test the do-no-harm check in predicate_reorder could never reject a
        # fence that serialises the plan. This matches what `parallel` means on PostgreSQL,
        # where it is the presence of a Gather node.
        par = any(o in ("Parallelism",) for o in ops)
        return {"cost": float(cost.group(1)) if cost else 0.0,
                "est_rows": float(rel.group(2)) if rel else 0.0,
                "index": idx,
                "parallel": par,
                "workers": (int(dop.group(1)) if dop and par else 0),
                "node": rel.group(1) if rel else "",
                "order": _mss_eval_order(xml, ops),
                "text": xml[:100000]}

    def estimate_rows(self, conn, table, where):
        try:
            p = self.plan(conn, f"SELECT * FROM {self.q(table)} WHERE {where}")
            return float(p["est_rows"])
        except Exception:
            return 0.0

    def sample_column(self, conn, table, col, n):
        """T-SQL TABLESAMPLE SYSTEM, same intent as the PostgreSQL path."""
        cur = self._cur(conn)
        rel = self.reltuples(conn, table) or 1
        pct = min(100.0, max(0.05, n * 500.0 / max(rel, 1)))
        vals = []
        try:
            cur.execute(f"SELECT TOP {n} CAST({self.q(col)} AS NVARCHAR(MAX)) "
                        f"FROM {self.q(table)} TABLESAMPLE SYSTEM ({pct} PERCENT) "
                        f"WHERE {self.q(col)} IS NOT NULL")
            vals = [r[0] for r in cur.fetchall()]
        except Exception:
            vals = []
        if len(vals) < min(n, 1000):
            try:
                cur.execute(f"SELECT TOP {n} CAST({self.q(col)} AS NVARCHAR(MAX)) "
                            f"FROM {self.q(table)} WHERE {self.q(col)} IS NOT NULL")
                vals = [r[0] for r in cur.fetchall()]
            except Exception:
                return []
        return [v for v in vals if isinstance(v, str)]

    def regex_hits(self, conn, table, col, pattern, n):
        """SQL Server 2025 ships REGEXP_LIKE; if it is unavailable the caller just loses
        this one feature rather than the whole run."""
        cur = self._cur(conn)
        try:
            cur.execute(f"SELECT COUNT(*) FROM (SELECT TOP {n} 1 AS x FROM {self.q(table)} "
                        f"WHERE {self.q(col)} IS NOT NULL AND REGEXP_LIKE({self.q(col)}, ?)) z",
                        pattern)
            return int(cur.fetchone()[0])
        except Exception:
            return 0

    def index_state(self, conn, table, col):
        """windex iff a nonclustered B-tree covers the column -- what ensure_indexes()
        builds on SQL Server. There is no trigram index here; the benchmark recorded the
        presence of THIS index, and whether the planner used it was measured, not assumed."""
        cur = self._cur(conn)
        try:
            cur.execute("""SELECT TOP 1 1 FROM sys.indexes i
                             JOIN sys.index_columns ic ON ic.object_id=i.object_id
                                                      AND ic.index_id=i.index_id
                             JOIN sys.columns c ON c.object_id=i.object_id
                                               AND c.column_id=ic.column_id
                            WHERE i.object_id=OBJECT_ID(?) AND c.name=? AND i.type_desc='NONCLUSTERED'""",
                        table, col)
            return "windex" if cur.fetchone() else "woindex"
        except Exception:
            return "woindex"

    def measure(self, conn, query, cold=False):
        """Execute for real via the benchmark's own runner: every column is assigned to a
        variable so the SELECT * plan is used but no rows are shipped. Server-reported
        ElapsedTime, and ActualRows off the executed plan."""
        cur = self._cur(conn)
        tbl, pred = _mss_split(query)
        if tbl not in self._coltypes:
            self._coltypes[tbl] = self.M.get_coltypes(cur, tbl)
        sql = self.M.build_assign(tbl, pred, self._coltypes[tbl], False)
        if cold:
            self.M.cold(cur)
        r = self.M.run_xml(cur, sql)
        ms = float(r["cold_s"]) * 1000.0 if r["cold_s"] != "" else float(r["wall_s"]) * 1000.0
        rows = r["actual_rows"] if r["actual_rows"] != "" else None
        return ms, rows

    def cold_reset(self, log=None):
        return False          # done per-measurement inside measure(); no service restart

    def needs_reconnect_after_cold(self):
        return False


class _MSSConn:
    """pyodbc.Connection rejects attribute assignment, so the connection and its cursor
    travel together in this holder. It quacks enough like a DB-API connection for the
    stages, which only ever pass it back to the engine."""
    __slots__ = ("conn", "cur")

    def __init__(self, conn, cur):
        self.conn, self.cur = conn, cur

    def cursor(self):
        return self.cur

    def rollback(self):
        try:
            self.conn.rollback()
        except Exception:
            pass

    def close(self):
        for o in (self.cur, self.conn):
            try:
                o.close()
            except Exception:
                pass


_MSS_SPLIT = re.compile(r"(?is)^\s*select\s+.*?\s+from\s+\[?(\w+)\]?\s+where\s+(.*?);?\s*$")


def _mss_split(query):
    m = _MSS_SPLIT.match(query.strip())
    if not m:
        raise ValueError(f"cannot split query into table/predicate: {query[:120]}")
    return m.group(1), m.group(2)


def _mss_eval_order(xml, ops):
    """Where the residual predicate sits relative to the Gather Streams exchange.

    On SQL Server the OFFSET 0 fence does NOT lower the degree of parallelism (verified:
    DegreeOfParallelism stays 8 and no row goal is created). What it does is move the
    residual ABOVE the exchange into the serial zone, so one thread evaluates it while
    the rest feed it -- which is why CASE, whose predicate stays below the exchange, is
    the right construct here.
    """
    if "Top" in ops and "Parallelism" in ops:
        return "forced-fence"
    low = xml.lower()
    if "case when" in low:
        return "forced-case"
    if any(o in ("Index Seek", "Clustered Index Seek") for o in ops):
        return "index-first"
    pr, pl = low.find("regexp_like"), low.find(" like ")
    if pr == -1:
        return "LIKE-first" if pl != -1 else "no-predicate"
    if pl == -1:
        return "REGEX-only"
    
    return "order-not-exposed"


# ------------------------------------------------------------------------------ factory
def make_engine(name: str, creds: dict) -> Engine:
    n = (name or "postgres").lower()
    if n in ("postgres", "postgresql", "pg"):
        return PostgresEngine(creds)
    if n in ("sqlserver", "mssql", "sql_server"):
        return SQLServerEngine(creds)
    raise ValueError(f"unknown engine '{name}' (expected postgres or sqlserver)")
