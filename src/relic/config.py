"""Connection and run settings.

Credentials come from the environment -- RELIC_MSSQL_SERVER (host,port;
default 127.0.0.1,1433), RELIC_MSSQL_USER (default sa), RELIC_MSSQL_PASSWORD, RELIC_MSSQL_DATABASE -- or from
src/relic/config.ini (copy config.example.ini; never commit it). The environment wins.
"""
from __future__ import annotations
import os, configparser

CONFIG_PATH = os.environ.get("RELIC_CONFIG") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini")


def load() -> configparser.ConfigParser:
    c = configparser.ConfigParser()
    c.read(CONFIG_PATH)
    return c


def engine_creds(engine: str | None = None) -> tuple[str, dict]:
    c = load()
    base = dict(c["database"]) if c.has_section("database") else {}
    eng = (engine or base.get("type", "sqlserver")).lower()
    sect = dict(c[eng]) if c.has_section(eng) else base
    creds = {"user": sect.get("user"), "password": sect.get("password"), "host": sect.get("host"),
             "port": sect.get("port"), "database": sect.get("database", "")}
    if eng in ("sqlserver", "mssql", "sql_server"):
        srv = os.environ.get("RELIC_MSSQL_SERVER")
        if srv:
            host, _, port = srv.partition(",")
            creds.update(host=host, port=port or "1433")
        creds["host"] = creds["host"] or "127.0.0.1"; creds["port"] = creds["port"] or "1433"
        creds["user"] = os.environ.get("RELIC_MSSQL_USER", creds["user"] or "sa")
        creds["password"] = os.environ.get("RELIC_MSSQL_PASSWORD", creds["password"] or "")
        creds["database"] = os.environ.get("RELIC_MSSQL_DATABASE", creds["database"] or "")
    return eng, creds


def run_settings() -> dict:
    c = load()
    s = dict(c["run"]) if c.has_section("run") else {}
    return {"select": s.get("select", "*"), "min_literal_len": int(s.get("min_literal_len", 1))}
