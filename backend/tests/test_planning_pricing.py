"""Deterministic planning pricing: the two owner anchors and the rounding rules.

Catalog hours are calibrated to reproduce (a) the 16-hour POC floor and (b) a
100-hour sprint for a typical greenfield SaaS plan. If an anchor test fails
after a catalog edit, the owner retuned on purpose -- update the anchor with
them, never silently.
"""

import pytest
from pydantic import ValidationError

from app.core.config import get_settings
from app.schemas.planning import PLANNING_KINDS, PlanningScopeInputs
from app.services.pricing.money import money, round_half_up


def test_money_lives_in_one_place() -> None:
    from app.services.pricing import thunderstaff

    assert thunderstaff.money is money
    assert money(78.125) == 78.13
    assert round_half_up(10.725, 2) == 10.73
    assert round_half_up(0.8333333, 3) == 0.833


def test_scope_inputs_normalize_llm_output() -> None:
    scope = PlanningScopeInputs(engagement_kind="greenfield", tier="", functional_areas="3", has_ux="true", rationale=["a", "b"])
    assert scope.tier is None
    assert scope.functional_areas == 3
    assert scope.has_ux is True
    assert scope.rationale == "a b"
    assert PLANNING_KINDS == ("greenfield", "brownfield", "audit")


def test_scope_inputs_reject_negative_counts_and_unknown_kinds() -> None:
    with pytest.raises(ValidationError):
        PlanningScopeInputs(engagement_kind="greenfield", functional_areas=1, ux_views=-1)
    with pytest.raises(ValidationError):
        PlanningScopeInputs(engagement_kind="greenfield", functional_areas=0)
    with pytest.raises(ValidationError):
        PlanningScopeInputs(engagement_kind="rewrite", functional_areas=1)


def test_planning_settings_defaults() -> None:
    settings = get_settings()
    assert settings.planning_efficiency_factor == 5.0
    assert settings.planning_sprint_hours == 100
    assert settings.planning_poc_floor_hours == 16
    assert settings.planning_max_hours == 1000
    assert (settings.planning_historical_fee_band_low, settings.planning_historical_fee_band_high) == (1000, 100000)
    assert settings.planning_catalog_version == "2026-10-09.1"
