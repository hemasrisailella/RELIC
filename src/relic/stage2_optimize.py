
from __future__ import annotations
import os, sys
from .types import ConversionResult, OptimizationResult

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

from . import reorder as _reorder
from . import db as _pgdb


class Stage2Optimizer:
    def __init__(self, conn, engine: str = "postgres", min_len: int = 1,
                 select: str = "*", db=None):
        self.conn = conn
        # `db` is the engine adapter that supplies selectivity and plan estimates.
        # Injecting it is what lets this stage run against SQL Server: reorder.optimize
        # defaults to the psycopg2 module otherwise.
        self.db = db
        self.engine = engine
        self.min_len = min_len
        self.select = select

    _collation_cache = {}

    def _binary_collation(self, table, column):
        """True unless the target column is a SQL Server string column that RELIC must not
        rewrite: one with a non-binary collation, or of a non-Unicode type. On VARCHAR and
        CHAR, LIKE ignores trailing blanks in the value while REGEXP_LIKE does not ('ab '
        LIKE 'ab' is true, REGEXP_LIKE('ab ', '^ab$') false; measured), so even an exact
        rewrite can return extra rows. On NVARCHAR and NCHAR the two agree. Other engines, and
        lookups that fail, are treated as rewritable: PostgreSQL's LIKE is case-sensitive under
        its default deterministic collations."""
        if self.engine != "sqlserver" or self.conn is None:
            return True
        key = (id(self.conn), table, column)
        if key not in self._collation_cache:
            coll = None
            try:
                cur = self.conn.cursor()
                cur.execute("SELECT collation_name, TYPE_NAME(system_type_id) FROM sys.columns "
                            "WHERE object_id = OBJECT_ID(?) AND name = ?", table, column)
                row = cur.fetchone()
                coll, typ = (row[0], (row[1] or "").lower()) if row else (None, "")
            except Exception:
                coll, typ = None, ""
            self._collation_cache[key] = (((coll is None) or ("_BIN" in coll.upper()))
                                          and typ not in ("varchar", "char", "text"))
        return self._collation_cache[key]

    def optimize(self, c: ConversionResult) -> OptimizationResult:
        if not c.translatable or not c.table or not c.column:
            return OptimizationResult(c.naive_query or c.original_query, "plain",
                                      "nothing to optimize", False)
        select = c.select or self.select      # preserve the original projection
        # Hand Stage 1's OWN predicate to Stage 2 -- never the raw pattern. Passing the
        # pattern made reorder.optimize() call build_rewrite() and translate a SECOND time
        # with different code, so Stage 1's output was discarded and any measured "Stage 2
        # gain" silently included a translator swap. Stage 2 only reorders and forces.
        where = (c.naive_query or "").split(" where ", 1)
        where_sql = where[1].strip() if len(where) > 1 else ""
        if not where_sql:
            return OptimizationResult(c.naive_query or c.original_query, "plain",
                                      "nothing to optimize", False)
        status, note = c.status, ""
        if not self._binary_collation(c.table, c.column):
            # Every equivalence RELIC relies on assumes a binary collation. Under any other,
            # LIKE need not even accept a superset: a negated bracket excludes the other case,
            # a range follows collation order, and a contraction ('ch' in Traditional Spanish)
            # is one character to '_' and to a literal. The query is left unchanged.
            return OptimizationResult(c.original_query, "plain",
                                      "column not rewritable: needs a binary collation and "
                                      "an NVARCHAR or NCHAR type", False)
        res = _reorder.optimize_stage1(self.conn, c.table, c.column, where_sql, status,
                                       select=select, engine=self.engine, db=self.db)
        mech = ("offset0" if res["mode"].startswith("offset0")
                else "case" if res["mode"].startswith("case") else "plain")
        opt_q = res.get("final_query") or \
            f"SELECT {select} FROM {c.table} WHERE {res['final_where']}"
        return OptimizationResult(
            optimized_query=opt_q,
            mechanism=mech,
            mode=res["mode"],
            forced=mech in ("offset0", "case"),
            like_order=res.get("like_order", []),
            or_terms=len(res.get("or_order", []) or res.get("like_order", [])),
            candidates=res.get("candidates", {}),
        )
