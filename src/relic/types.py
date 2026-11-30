
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ConversionResult:                 # Stage 1
    translatable: bool
    status: str                         # "complete" | "partial" | "impossible"
    original_query: str
    naive_query: Optional[str] = None   # Stage 1's rewrite, before Stage 2 orders and forces it
    table: str = ""
    column: str = ""
    pattern: str = ""
    select: str = "*"                   # the original query's projection, preserved downstream


@dataclass
class OptimizationResult:               # Stage 2
    optimized_query: str
    mechanism: str                      # "plain" (unforced) | "case" | "offset0" (the OFFSET 0 fence)
    mode: str                           # human-readable reason
    forced: bool                        # did Stage 2 emit an order-forcing construct?
    like_order: List[Dict[str, Any]] = field(default_factory=list)
    or_terms: int = 0
    candidates: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Plans:
    orig_plan: str = ""
    naive_plan: str = ""
    opt_plan: str = ""


@dataclass
class FeatureVector:                    # Stage 3
    features: Dict[str, Any] = field(default_factory=dict)
    plans: Plans = field(default_factory=Plans)
    card_inputs: Dict[str, Any] = field(default_factory=dict)   # what relic.gate_card.render needs

    def get(self, key: str, default: Any = None) -> Any:
        return self.features.get(key, default)


@dataclass
class Decision:                         # Stage 4
    should_rewrite: bool
    score: float                        # P(the rewrite is not slower); 0 when the cost rule declines
    predictor: str                      # "cost rule" | "stack" | "tree"
    threshold: float = 0.0
    detail: str = ""


@dataclass
class PipelineResult:
    query: str
    engine: str
    decision: str                       # "rewrite" | "keep_original"
    chosen_query: str
    reason: str
    stopped_at: str = ""
    conversion: Optional[ConversionResult] = None
    optimization: Optional[OptimizationResult] = None
    features: Optional[FeatureVector] = None
    prediction: Optional[Decision] = None

    def summary(self) -> str:
        L = [f"decision = {self.decision}   ({self.reason})"]
        if self.conversion:
            L.append(f"  1 convert  : status={self.conversion.status}")
        if self.optimization:
            o = self.optimization
            L.append(f"  2 optimize : form={o.mechanism} forced={o.forced} -- {o.mode}")
        if self.features:
            f = self.features
            L.append(f"  3 features : {len(f.features)} features; estimated cost ratio original/rewrite "
                     f"{10 ** f.get('pd_log_cost_ratio', 0):.3g}; LIKE terms {int(f.get('like_terms', 0))}")
        if self.prediction:
            p = self.prediction
            L.append(f"  4 gate     : {p.predictor} -- {p.detail}")
        L.append(f"  chosen     : {self.chosen_query}")
        return "\n".join(L)
