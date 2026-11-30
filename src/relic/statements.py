
from __future__ import annotations
import re

_LITERAL = re.compile(r"(?<![A-Za-z0-9_@#$])(N?)('(?:[^']|'')*')")


def nprefix(sql: str) -> str:
    """Return `sql` with every string literal N-prefixed (idempotent)."""
    if not sql:
        return sql
    return _LITERAL.sub(lambda m: "N" + m.group(2), sql)


_SELECT_STAR = re.compile(r"^\s*SELECT\s+\*\s+", re.IGNORECASE)


def hint_noindex(query, tbl):
    """Attach the woindex hint to the base table. The base table is the first
    `FROM <tbl>`; the outer FROM of a Stage-2 fence is `FROM (`, so the hint lands
    inside the derived table, which is where the scan happens."""
    pat = re.compile(r"\bFROM\s+\[?%s\]?" % re.escape(tbl), re.IGNORECASE)
    q, n = pat.subn(f"FROM [{tbl}] WITH (INDEX(0))", query, count=1)
    if not n:
        raise ValueError(f"cannot attach the no-index hint: [{tbl}] not found in {query[:90]!r}")
    return q


def build_assign_any(query, tbl, coltypes, force_scan):
    """Variable-assignment wrapper for ANY query shape, not just `select * from t where p`:
    keeps the query verbatim and only (a) swaps the OUTER `SELECT *` for the assignment list, so
    the SELECT * plan is used but no rows are shipped, and (b) attaches WITH (INDEX(0)) to
    the base table for the woindex regime -- inside the derived table when there is one,
    which is where the scan actually happens."""
    if not coltypes:
        raise RuntimeError(f"table [{tbl}] has no columns on this server "
                           f"(OBJECT_ID is NULL) -- it was never migrated")
    q = query.rstrip().rstrip(";")
    if force_scan:
        q = hint_noindex(q, tbl)
    decls = ", ".join(f"@c{i} {dt}" for i, (nm, dt) in enumerate(coltypes))
    assigns = ", ".join(f"@c{i}=[{nm}]" for i, (nm, dt) in enumerate(coltypes))
    if not _SELECT_STAR.match(q):
        raise ValueError(f"query does not start with SELECT *: {q[:90]!r}")
    q = _SELECT_STAR.sub(f"SELECT {assigns} ", q, count=1)
    return f"DECLARE {decls}; {q};"


def get_coltypes(cur, tbl):
    """[(col_name, tsql_decl_type)] for every column, to DECLARE assignment variables
    that hold each column's value (forces the plan to read all columns like SELECT *)."""
    cur.execute("""SELECT c.name, ty.name, c.max_length, c.precision, c.scale
                   FROM sys.columns c JOIN sys.types ty ON c.user_type_id=ty.user_type_id
                   WHERE c.object_id=OBJECT_ID(?) ORDER BY c.column_id""", tbl)
    out = []
    for nm, tn, ml, pr, sc in cur.fetchall():
        tn = tn.lower()
        if tn in ("nvarchar", "nchar"):
            dt = f"NVARCHAR({'max' if ml == -1 else ml // 2})"
        elif tn in ("varchar", "char"):
            dt = f"VARCHAR({'max' if ml == -1 else ml})"
        elif tn in ("decimal", "numeric"):
            dt = f"DECIMAL({pr},{sc})"
        elif tn in ("datetime2", "time", "datetimeoffset"):
            dt = f"{tn.upper()}({sc})"
        else:
            dt = tn.upper()
        out.append((nm, dt))
    return out


def showplan_select(cur, sql):
    """Estimated plan of the batch's SELECT statement: SET SHOWPLAN_XML compiles, nothing runs."""
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); docs = []
        while True:
            if cur.description:
                docs += [str(r[0]) for r in cur.fetchall() if r and r[0]]
            if not cur.nextset():
                break
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    return next(d for d in docs if 'StatementType="SELECT"' in d)
