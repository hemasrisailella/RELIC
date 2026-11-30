
from __future__ import annotations
import logging, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LOG = os.environ.get("RELIC_LOG") or "relic_pipeline.log"   # in the working directory


def get_logger(name: str = "pipeline_v2", path: str = None, level: int = logging.INFO,
               to_stdout: bool = True) -> logging.Logger:
    path = path or DEFAULT_LOG
    log = logging.getLogger(name)
    log.setLevel(level)
    log.propagate = False
    if log.handlers:                      # already configured in this process
        return log
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    fh = logging.FileHandler(path, mode="a", encoding="utf-8")
    fh.setFormatter(fmt); fh.setLevel(level); log.addHandler(fh)
    if to_stdout:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt); sh.setLevel(level); log.addHandler(sh)
    log.info("=" * 96)
    log.info(f"log file: {path}")
    return log


_CTRL = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def log_sql(log, label: str, sql: str, indent: str = "    "):
    """SQL is logged in full -- truncating it makes a log useless for reproducing a run.

    Control characters inside string literals are shown ESCAPED rather than emitted
    raw. A pattern such as `[=-](.+)?\n` translates to a LIKE whose literal contains a
    real newline byte (Python's re decodes the escape, and the translator emits the
    decoded character), so logging it verbatim splits one statement across five lines
    and makes the log look like the query was mangled. The SQL itself is unchanged --
    the newline is semantically required and the rewrite is sound; only this rendering
    escapes it.
    """
    log.info(f"{label}:")
    text = sql or ""
    for ch, esc in _CTRL.items():
        text = text.replace(ch, esc)
    log.info(f"{indent}{text}")
