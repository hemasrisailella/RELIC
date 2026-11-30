"""Statement builders of the timing harness: the variable-assignment wrapper every measured query is run in
(build_assign_any, so no rows are shipped), the no-index hint of the woindex regime, and the column newline
check. Taken verbatim from the working tree's run_matrix_mss_v3.py, whose own campaign is not part of this paper."""
import re


_SELECT_STAR = re.compile(r"^\s*SELECT\s+\*\s+", re.IGNORECASE)


_NEWLINE_CACHE = {}


def column_has_newline(cur, tbl, col):
    """Does this column contain a newline anywhere? Decides whether '.'/'.*' may be
    translated exactly on SQL Server, whose RE2 '.' excludes '\n' while LIKE's '_'/'%'
    do not. Cached per (table, column); one scan each."""
    key = (tbl, col)
    if key not in _NEWLINE_CACHE:
        try:
            cur.execute("SELECT TOP 1 1 FROM [%s] WHERE CHARINDEX(CHAR(10), "
                        "CAST([%s] AS NVARCHAR(MAX))) > 0" % (tbl, col))
            _NEWLINE_CACHE[key] = cur.fetchone() is not None
        except Exception:
            _NEWLINE_CACHE[key] = True          # conservative: assume it may
    return _NEWLINE_CACHE[key]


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
    """Variable-assignment wrapper for ANY query shape, not just `select * from t where p`.

    M.build_assign composes the statement from a table and a predicate, which cannot
    express the fenced form Stage 2 emits on SQL Server:

        SELECT * FROM (SELECT * FROM t WHERE <like>
                       ORDER BY (SELECT NULL) OFFSET 0 ROWS) _pf WHERE <regex>

    M.parse_pred returns None for it, so the fence could never be measured. Here we keep
    the query verbatim and only (a) swap the OUTER `SELECT *` for the assignment list, so
    the SELECT * plan is used but no rows are shipped, and (b) attach WITH (INDEX(0)) to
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
