"""Activity split, activities_excluded and the AI adjustment (planning-suite spec 6.4.3, 6.5)."""

from decimal import Decimal

import pytest

from app.estimation.engine.activities import activities_in_scope, activity_split, phase_ratios
from app.estimation.engine.ai import item_ai_r
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.schemas import AiOverrides, ItemClassification
from app.estimation.registry import registry

REG = registry()
D = Decimal
R = D(1) - D(1) / D("1.2608")


def test_split_normalises_by_the_printed_sum() -> None:
    hours = activity_split(D("1231.36"), phase_ratios("new_development", REG))
    assert sum(hours.values()) == D("1231.36")
    assert hours["build"] == D("1231.36") * D("41.2") / D("100.1")
    sdb = (hours["specify"] + hours["design"] + hours["build"]) / D("1231.36")
    assert sdb.quantize(D("1E-20")) == (D("66.9") / D("100.1")).quantize(D("1E-20"))


def test_enhancement_ratios_sum_to_100() -> None:
    hours = activity_split(D("100"), phase_ratios("enhancement", REG))
    assert hours["test"] == D("33.2")


def test_only_implement_can_be_excluded() -> None:
    assert activities_in_scope([]) == ("plan", "specify", "design", "build", "test", "implement")
    assert activities_in_scope(["implement"]) == ("plan", "specify", "design", "build", "test")
    for bad in (["build"], ["test"], ["plan"], ["deploy"]):
        with pytest.raises(EstimationError):
            activities_in_scope(bad)


def _c(**kw) -> ItemClassification:
    base = dict(item_id="EP-1", ai_activity_class="feature_code", complexity="nominal")
    base.update(kw)
    return ItemClassification(**base)


def test_eligible_classes_take_the_exact_anchor() -> None:
    for cls in ("feature_code", "crud_boilerplate"):
        for cplx in ("very_low", "low", "nominal"):
            decision = item_ai_r(_c(ai_activity_class=cls, complexity=cplx), True, REG)
            assert decision.r == R and decision.reason == "eligible"


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"complexity": "high"}, "complexity_high"),
        ({"complexity": "extra_high"}, "complexity_high"),
        ({"ai_activity_class": "mechanical_refactoring"}, "class_ineligible"),
        ({"ai_activity_class": "debugging"}, "class_ineligible"),
        ({"ai_activity_class": None}, "no_majority"),
        ({"ai_component": True}, "ai_component"),
        ({"overrides": AiOverrides(large_legacy_codebase=True)}, "override"),
        ({"overrides": AiOverrides(stack_new_to_hoyack=True)}, "override"),
        ({"overrides": AiOverrides(low_popularity_language=True)}, "override"),
    ],
)
def test_ineligible_items_take_zero(kw: dict, reason: str) -> None:
    decision = item_ai_r(_c(**kw), True, REG)
    assert (decision.r, decision.reason) == (D(0), reason)


def test_vintage_guard_zeroes_r() -> None:
    assert item_ai_r(_c(), False, REG).reason == "vintage_guard"
    assert item_ai_r(_c(), False, REG).r == D(0)
