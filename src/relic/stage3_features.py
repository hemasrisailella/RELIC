
from __future__ import annotations
import re
from .types import ConversionResult, OptimizationResult, FeatureVector, Plans
from .plan_digest import digest, pair_features
from .regex_structure import analyze, complexity_of
from .column_profile import ColumnProfiler, trigram_features
from .statements import build_assign_any, get_coltypes, nprefix, showplan_select

_LIB = ("length", "alternation_count", "charclass_count", "max_literal_run", "has_backref", "has_lookahead",
        "has_neg_class", "has_bounded_repeat", "anchored_start", "anchored_end")
_NONCLUSTERED = re.compile(r'Index="\[[^\]]+\]"[^>]*IndexKind="NonClustered"')


def count_likes(sql: str) -> int:
    """The LIKE count as the gate's training data counted it (the campaign's like_terms): every word LIKE in the
    rewrite, a pattern's own 'like' included, so the feature means what it meant in training."""
    return len(re.findall(r"\bLIKE\b", sql, re.I))


class Stage3Features:
    """force_scan compiles both statements with the campaign's no-index hint, as its no-index regime was compiled on
    an indexed column; a deployment leaves it off and compiles the queries as written."""

    def __init__(self, conn, engine, database: str, profiler: ColumnProfiler | None = None, force_scan: bool = False):
        self.conn, self.engine, self.database = conn, engine, database
        self.profiler = profiler or ColumnProfiler()
        self.force_scan = force_scan
        self._types = {}

    def statements(self, c: ConversionResult, o: OptimizationResult):
        """The two statements compiled: the campaign's assignment form of the original and of the rewrite."""
        cur = self.conn.cursor()
        if c.table.lower() not in self._types:
            self._types[c.table.lower()] = get_coltypes(cur, c.table)
        ct = self._types[c.table.lower()]
        return (nprefix(build_assign_any(c.original_query, c.table, ct, self.force_scan)),
                nprefix(build_assign_any(o.optimized_query, c.table, ct, self.force_scan)))

    def extract(self, c: ConversionResult, o: OptimizationResult) -> FeatureVector:
        so, sw = self.statements(c, o)
        cur = self.conn.cursor()
        xo, xw = showplan_select(cur, so), showplan_select(cur, sw)
        do, dw = digest(xo), digest(xw)
        f = {}
        a = analyze(c.pattern)
        for k in _LIB:
            f["lib_" + k] = float(a.get(k) or 0)
        f["lib_complexity_ord"] = {"simple": 0, "medium": 1, "complex": 2}.get(str(complexity_of(a, c.status)).lower(), 1)
        lt = count_likes(o.optimized_query)
        f["like_terms"] = float(lt)
        f["is_partial"] = 1.0 if c.status == "partial" else 0.0
        for m in ("case", "offset0", "plain"):
            f["mech_" + m] = 1.0 if o.mechanism == m else 0.0
        prof = self.profiler.profile(self.conn, self.database, c.table, c.column)
        for k in ("reltuples", "avg_len", "max_len", "alphabet", "char_entropy", "n_distinct", "null_frac"):
            f["col_" + k] = float(prof[k])
        tf = trigram_features(c.pattern, prof)
        f.update(tf)
        f.update(pair_features(do, dw))
        regime = self.engine.index_state(self.conn, c.table, c.column)
        card = dict(dataset=self.database, table=c.table, column=c.column, pattern=c.pattern, rewrite=o.optimized_query,
                    like_terms=lt, alternation_count=f["lib_alternation_count"], status=c.status, regime=regime,
                    profile=prof, mean_trigram_freq=tf["mean_trigram_freq"],
                    orig_index_used=bool(_NONCLUSTERED.search(xo or "")), rw_index_used=bool(_NONCLUSTERED.search(xw or "")),
                    orig_digest=do, rw_digest=dw)
        return FeatureVector(features=f, plans=Plans(orig_plan=xo, opt_plan=xw), card_inputs=card)
