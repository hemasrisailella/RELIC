"""Compile a statement (SHOWPLAN_XML) and read the conjuncts of its plan in evaluation order: the helpers of the
conjunct-placement probe, taken verbatim from it; probe 16b uses them."""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
import pyodbc, xml.etree.ElementTree as ET


NS = "{http://schemas.microsoft.com/sqlserver/2004/07/showplan}"


CONN = {}


def cursor(db):
    if db not in CONN:
        c = pyodbc.connect("DRIVER={ODBC Driver 18 for SQL Server};SERVER=" + _layout.MSSQL_SERVER + ";UID=" + _layout.MSSQL_USER + ";PWD=" + _layout.MSSQL_PASSWORD +
                           f";TrustServerCertificate=yes;Encrypt=optional;DATABASE={db}",
                           timeout=30)
        c.timeout = 300; CONN[db] = c.cursor()
    return CONN[db]


def showplan(cur, sql):
    cur.execute("SET SHOWPLAN_XML ON")
    try:
        cur.execute(sql); x = cur.fetchone()[0]
        while cur.nextset():
            try: x = cur.fetchone()[0]
            except Exception: pass
    finally:
        cur.execute("SET SHOWPLAN_XML OFF")
    return ET.fromstring(x)


def klass(so):
    if any(i.get("FunctionName", "").lower() == "regexp_like" for i in so.iter(f"{NS}Intrinsic")):
        return "regex"                        # nested operators carry no ScalarString
    lg = so.find(f"{NS}Logical")
    return "or" if lg is not None and lg.get("Operation") == "OR" else "atom"


def conjuncts(so):
    lg = so.find(f"{NS}Logical")
    if lg is not None and lg.get("Operation") == "AND":
        return [k for ch in lg.findall(f"{NS}ScalarOperator") for k in conjuncts(ch)]
    return [klass(so)]


def sequence(root):
    """Conjunct classes in evaluation order: the deepest operator (the scan) first, then up."""
    seq = []

    def walk(op):
        for el in op:                                   # the operator element, e.g. <TableScan>
            for child in el.findall(f"{NS}RelOp"):
                walk(child)
        for el in op:
            p = el.find(f"{NS}Predicate")
            so = p.find(f"{NS}ScalarOperator") if p is not None else None
            if so is not None:
                seq.extend(conjuncts(so))
    walk(root.find(f".//{NS}QueryPlan/{NS}RelOp"))
    return seq


def site(root):
    """PhysicalOp of the operator whose predicate holds the regex."""
    for op in root.iter(f"{NS}RelOp"):
        for el in op:
            p = el.find(f"{NS}Predicate")
            if p is not None and any(i.get("FunctionName", "").lower() == "regexp_like"
                                     for i in p.iter(f"{NS}Intrinsic")):
                return op.get("PhysicalOp")
    return None
