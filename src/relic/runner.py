
from __future__ import annotations
from .types import PipelineResult
from .stage1_convert import Stage1Converter
from .stage2_optimize import Stage2Optimizer
from .stage3_features import Stage3Features
from .stage4_gate import Gate, DEFAULT_SPEC
from .column_profile import ColumnProfiler
from .gate_card import render as render_card
from .config import engine_creds, run_settings
from .logging_setup import get_logger, log_sql
from .engines import make_engine
from . import translate as _rt


class Pipeline:
    def __init__(self, database: str = "", engine: str = "sqlserver", gate_spec: str = DEFAULT_SPEC,
                 scorer=None, log=None, profiler: ColumnProfiler | None = None, force_scan: bool = False):
        s = run_settings()
        self.engine, self.creds = engine_creds(engine)
        self.db = make_engine(self.engine, self.creds)
        self.database = database or self.creds["database"]
        self.select, self.min_len = s["select"], s["min_literal_len"]
        self.log = log or get_logger()
        self._conn, self._supp_cache = None, {}
        # LIKE reads a character outside the BMP as two UTF-16 units, so Stage 1 must know whether the target column
        # holds any; it asks once per column (relic.translate._COL_SUPPLEMENTARY)
        self.stage1 = Stage1Converter(min_len=self.min_len, engine=self.engine,
                                      supplementary_check=self._holds_supplementary if self.engine == "sqlserver" else None)
        self.gate = Gate(gate_spec, scorer=scorer)
        self.profiler = profiler or ColumnProfiler()
        self.force_scan = force_scan            # the campaign's no-index hint (relic.statements); off in deployment

    def conn(self):
        if self._conn is None:
            self._conn = self.db.connect(self.database)
        return self._conn

    def close(self):
        try:
            if self._conn:
                self._conn.close()
        except Exception:
            pass
        self._conn = None

    def _holds_supplementary(self, table, column):
        """True when the column holds a character outside the BMP, or when that cannot be found out: one probe per
        column, cached for the pipeline's lifetime."""
        key = (table.lower(), column.lower())
        if key not in self._supp_cache:
            try:
                cur = self.conn().cur
                t, c = table.replace("]", "]]"), column.replace("]", "]]")
                cur.execute(f"SELECT TOP 1 1 FROM [{t}] WHERE [{c}] LIKE N'%[' + NCHAR(0xD800) + N'-' + NCHAR(0xDBFF) + N']%'")
                self._supp_cache[key] = cur.fetchone() is not None
            except Exception:
                self._supp_cache[key] = True                  # unknown: treat as holding some (sound)
            self.log.info(f"[stage1] {table}.{column} holds characters outside the BMP: {self._supp_cache[key]}")
        return self._supp_cache[key]

    def run(self, query: str) -> PipelineResult:
        L = self.log
        L.info("=" * 96); log_sql(L, "QUERY", query)

        def keep(reason, at, **kw):
            L.info(f"DECISION: keep the original  (stopped at {at}: {reason})")
            return PipelineResult(query=query, engine=self.engine, decision="keep_original", chosen_query=query,
                                  reason=reason, stopped_at=at, **kw)

        c = self.stage1.convert(query)                                         # ---- Stage 1
        L.info(f"[stage1] status={c.status} target={c.table}.{c.column}")
        if not c.translatable:
            return keep("not convertible to LIKE", "stage1", conversion=c)
        log_sql(L, "[stage1] rewrite", c.naive_query)
        # Stage 1 resets the translator's engine on return; Stage 2 renders literals through it, so it is pinned for
        # Stages 2 and 3 as the campaign pinned it (otherwise a literal would take PostgreSQL's E'...' form)
        etok = _rt._ENGINE.set(self.engine)
        try:
            o = Stage2Optimizer(self.conn(), engine=self.engine, min_len=self.min_len, select=self.select,
                                db=self.db).optimize(c)                        # ---- Stage 2
            L.info(f"[stage2] form={o.mechanism} -- {o.mode}")
            if o.optimized_query.strip() == c.original_query.strip():
                return keep(o.mode, "stage2", conversion=c, optimization=o)
            log_sql(L, "[stage2] rewrite as emitted", o.optimized_query)
            fv = Stage3Features(self.conn(), self.db, self.database, self.profiler,
                                force_scan=self.force_scan).extract(c, o)      # ---- Stage 3
        finally:
            _rt._ENGINE.reset(etok)
        L.info(f"[stage3] {len(fv.features)} features; log10 estimated cost ratio {fv.get('pd_log_cost_ratio'):.3f}")
        card = render_card(fv.card_inputs) if self.gate.scorer is not None else None
        d = self.gate.decide(fv, card)                                         # ---- Stage 4
        L.info(f"[stage4] {d.predictor}: {d.detail}")
        if not d.should_rewrite:
            return keep(f"gate declined ({d.predictor}: {d.detail})", "stage4", conversion=c, optimization=o,
                        features=fv, prediction=d)
        L.info("DECISION: rewrite")
        return PipelineResult(query=query, engine=self.engine, decision="rewrite", chosen_query=o.optimized_query,
                              reason=f"gate accepted ({d.predictor})", stopped_at="stage4", conversion=c,
                              optimization=o, features=fv, prediction=d)
