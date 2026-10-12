"""AI adjustment, policy AI-ADJ v1 (planning-suite spec 6.5)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.estimation.engine.schemas import ItemClassification
from app.estimation.registry import Registry

ELIGIBLE_CLASSES = frozenset({"feature_code", "crud_boilerplate"})
HIGH_COMPLEXITY = frozenset({"high", "very_high", "extra_high"})


@dataclass(frozen=True)
class AiDecision:
    r: Decimal
    reason: str


def item_ai_r(classification: ItemClassification, ai_applicable: bool, reg: Registry) -> AiDecision:
    """r for one item, applied later to its Specify, Design and Build hours only.

    ``ai_applicable`` is the vintage guard from the PDR selection: false when the
    baseline data are 2023 or later, or the rate is Hoyack-measured (already AI-inclusive).
    """
    zero = Decimal(0)
    if not ai_applicable:
        return AiDecision(zero, "vintage_guard")
    if classification.ai_activity_class is None:
        return AiDecision(zero, "no_majority")
    if classification.ai_component:
        return AiDecision(zero, "ai_component")
    if classification.overrides.any():
        return AiDecision(zero, "override")
    if classification.complexity in HIGH_COMPLEXITY:
        return AiDecision(zero, "complexity_high")
    if classification.ai_activity_class not in ELIGIBLE_CLASSES:
        return AiDecision(zero, "class_ineligible")
    return AiDecision(reg["ai.r.anchor"], "eligible")
