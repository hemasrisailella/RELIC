
from __future__ import annotations
import json, math, os
import numpy as np
from .types import Decision, FeatureVector

DEFAULT_SPEC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "gate", "gate_spec.json")


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)                    # as the combiner was fitted (experiments/gate/stack_common.py)
    return math.log(p / (1 - p))


class Gate:
    def __init__(self, spec_path: str = DEFAULT_SPEC, scorer=None):
        from xgboost import XGBClassifier
        self.spec = json.load(open(spec_path))
        base = os.path.dirname(spec_path)
        self.models = []
        for f in self.spec["tree"]["files"]:
            m = XGBClassifier(); m.load_model(os.path.join(base, f)); self.models.append(m)
        self.features = self.spec["features"]
        self.scorer = scorer                              # callable(card_text) -> P(not slower), e.g. llm_scorer.QwenCardScorer

    def tree_score(self, fv: FeatureVector) -> float:
        """Mean P(not slower) of the ten trees; a feature Stage 3 could not compute goes in as missing (NaN)."""
        x = np.array([[float(fv.features.get(k, float("nan"))) for k in self.features]], dtype=np.float32)
        return self.tree_score_vector(x)

    def tree_score_vector(self, x: np.ndarray) -> float:
        """The same for one row already in feature order (self.features)."""
        return float(sum(m.predict_proba(x)[0, 1] for m in self.models) / len(self.models))

    def decide(self, fv: FeatureVector, card: str | None = None) -> Decision:
        ratio = fv.features.get("pd_log_cost_ratio")
        if ratio is None or not ratio > 0:
            return Decision(False, 0.0, "cost rule", threshold=0.0,
                            detail=f"estimated cost ratio original/rewrite {10 ** ratio if ratio is not None else float('nan'):.3g} <= 1")
        pt = self.tree_score(fv)
        if self.scorer is not None and card is not None:
            pl = float(self.scorer(card))
            c = self.spec["combiner"]
            z = c["intercept"] + c["coef"][0] * _logit(pt) + c["coef"][1] * _logit(pl)
            p = 1.0 / (1.0 + math.exp(-z)); thr = self.spec["threshold_stack"]
            return Decision(p >= thr, p, "stack", threshold=thr,
                            detail=f"P(not slower): trees {pt:.4f}, language model {pl:.4f}, stack {p:.4f}; threshold {thr:.4f}")
        thr = self.spec["threshold_tree"]
        return Decision(pt >= thr, pt, "tree", threshold=thr,
                        detail=f"P(not slower) from the trees alone {pt:.4f}; threshold {thr:.4f} (no language-model scorer)")
