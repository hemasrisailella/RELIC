"""Minimal SQL Server connection helper.

Extracted from experiments/campaign/harness.py so the package has no dependency on the
benchmark harness. Connection details come from config.ini like everything else; the
literal connection string that the original hard-coded is the fallback default.
"""
from __future__ import annotations
import os

QUERY_TIMEOUT = 3600          # a pathological scan aborts rather than wedging the run


def connection_string(creds: dict | None = None) -> str:
    creds = creds or {}
    return creds.get("dsn") or os.environ.get("RELIC_MSSQL_DSN") or (
        "DRIVER={ODBC Driver 18 for SQL Server};SERVER=%s,%s;UID=%s;PWD=%s;"
        "Encrypt=no;TrustServerCertificate=yes" % (
            creds.get("host", "127.0.0.1"), creds.get("port", "1433"),
            creds.get("user", "sa"), creds.get("password", ""))
    )


def connect(db: str, creds: dict | None = None):
    """(connection, cursor) positioned on `db`, autocommit on."""
    import pyodbc
    c = pyodbc.connect(connection_string(creds), autocommit=True)
    c.timeout = QUERY_TIMEOUT
    cur = c.cursor()
    cur.execute("USE [%s]" % db.replace("]", "]]"))
    return c, cur
