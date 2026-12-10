"""Software development planning fee engine: quantity rules, tier rules and refusals."""
from decimal import Decimal as D

import pytest

from app.offer_templates.shared import RuleError
from app.offer_templates.software_development.config import (
    BlocksOver,
    Once,
    PerDriver,
    PlanningItem,
)
from app.offer_templates.software_development.planning import (
    PlanningLine,
    PlanningPrice,
    item_quantity,
    price_planning,
)
from tests.sd_fixtures import hoyack_config


def catalog():
    return hoyack_config().planning


def item(key: str) -> PlanningItem:
    return next(i for i in catalog().items if i.key == key)


def scope(**values) -> dict[str, D]:
    base = {"functional_areas": 3, "ux_views": 0, "external_integrations": 0, "research_items": 0, "repos_or_locations": 0,
            "approx_loc_k": 0, "has_ux": 0, "prototype": 0, "client_hard_specs": 0, "compliance_or_nfr": 0}
    base.update(values)
    return {key: D(value) for key, value in base.items()}


def price(s: dict[str, D], **kwargs) -> PlanningPrice:
    options = {"kind": "greenfield", "tier": None, "billing": "catalog_tier", "rate": D(150)}
    options.update(kwargs)
    return price_planning(catalog(), s, **options)


def test_blocks_over_rounds_up():
    assert isinstance(item("frd").quantity, BlocksOver)
    assert item_quantity(item("frd"), scope(functional_areas=11), "greenfield", "sprint") == D(2)
    assert item_quantity(item("frd"), scope(functional_areas=5), "greenfield", "sprint") == D(0)
    assert item_quantity(item("frd"), scope(functional_areas=6), "greenfield", "sprint") == D(1)
    assert item_quantity(item("frd"), scope(functional_areas=10), "greenfield", "sprint") == D(1)


def test_per_driver_omitted_when_zero():
    assert isinstance(item("research").quantity, PerDriver)
    assert item_quantity(item("research"), scope(research_items=0), "greenfield", "sprint") is None
    assert item_quantity(item("research"), scope(research_items=2), "greenfield", "sprint") == D(2)
    # backend_spec keeps a zero count: the fixed hours still apply
    assert item_quantity(item("backend_spec"), scope(external_integrations=0), "greenfield", "sprint") == D(0)
    assert item_quantity(item("inventory_loc"), scope(approx_loc_k=250), "brownfield", "sprint") == D("2.5")


def test_once_and_kind_and_flag_gating():
    assert isinstance(item("intake").quantity, Once)
    assert item_quantity(item("intake"), scope(), "audit", "poc") == D(1)
    assert item_quantity(item("db_spec"), scope(), "audit", "poc") is None  # kind not listed
    assert item_quantity(item("nfr"), scope(compliance_or_nfr=0), "greenfield", "sprint") is None
    assert item_quantity(item("nfr"), scope(compliance_or_nfr=1), "greenfield", "sprint") == D(1)


def test_omit_tiers_drops_code_planning_at_poc():
    assert item_quantity(item("code_planning"), scope(), "greenfield", "poc") is None
    assert item_quantity(item("code_planning"), scope(), "greenfield", "sprint") == D(1)
    poc = price(scope(), tier="poc")
    sprint = price(scope(), tier="sprint")
    assert "code_planning" not in [line.key for line in poc.lines]
    assert "code_planning" in [line.key for line in sprint.lines]


def test_over_ceiling_raises():
    small = catalog().model_copy(update={"rules": catalog().rules.model_copy(update={"max_hours": 20})})
    with pytest.raises(RuleError) as error:
        price_planning(small, scope(), kind="greenfield", tier=None, billing="catalog_tier", rate=D(150))
    assert error.value.code == "planning_over_ceiling"


def test_negative_count_is_incoherent():
    with pytest.raises(RuleError) as error:
        price(scope(research_items=-1))
    assert error.value.code == "scope_incoherent"


@pytest.mark.parametrize("values", [
    {"functional_areas": 0},
    {"prototype": 1, "has_ux": 1, "ux_views": 0},
    {"ux_views": 4, "has_ux": 0},
])
def test_incoherent_scopes(values):
    with pytest.raises(RuleError) as error:
        price(scope(**values))
    assert error.value.code == "scope_incoherent"


@pytest.mark.parametrize("values", [{"repos_or_locations": 0}, {"repos_or_locations": 1, "ux_views": 2, "has_ux": 1}])
def test_audit_needs_a_repository_and_no_ux(values):
    with pytest.raises(RuleError) as error:
        price(scope(**values), kind="audit")
    assert error.value.code == "scope_incoherent"


def test_missing_driver_is_quantity_unknown():
    s = scope()
    del s["functional_areas"]
    with pytest.raises(RuleError) as error:
        item_quantity(item("frd"), s, "greenfield", "sprint")
    assert error.value.code == "quantity_unknown"
    with pytest.raises(RuleError) as error:
        price(s)
    assert error.value.code == "quantity_unknown"


def test_missing_flag_is_quantity_unknown():
    s = scope()
    del s["compliance_or_nfr"]
    with pytest.raises(RuleError) as error:
        item_quantity(item("nfr"), s, "greenfield", "sprint")
    assert error.value.code == "quantity_unknown"


def test_non_finite_number_is_out_of_range():
    with pytest.raises(RuleError) as error:
        price(scope(functional_areas=D("Infinity")))
    assert error.value.code == "number_out_of_range"
    with pytest.raises(RuleError) as error:
        price(scope(), rate=D(0))
    assert error.value.code == "number_out_of_range"


def test_only_items_restricts_the_catalog():
    full = price(scope(functional_areas=12), tier="poc")
    narrow = price(scope(functional_areas=12), tier="poc", only_items=["intake"])
    assert [line.key for line in narrow.lines] == ["intake"]
    assert narrow.subtotal_hours < full.subtotal_hours
    assert isinstance(narrow.lines[0], PlanningLine)


def test_audit_picks_poc_below_threshold_and_sprint_at_it():
    small = price(scope(repos_or_locations=1), kind="audit")
    assert (small.tier, small.tier_source) == ("poc", "calculator")
    big = price(scope(repos_or_locations=3, approx_loc_k=250), kind="audit")
    assert (big.tier, big.tier_source) == ("sprint", "calculator")


def test_requested_tier_is_kept_even_above_program_threshold():
    result = price(scope(functional_areas=60, ux_views=20, has_ux=1, external_integrations=10), tier="sprint")
    assert (result.tier, result.tier_source) == ("sprint", "requested")


def test_actual_hours_bills_whole_hours_without_floor():
    result = price(scope(), billing="actual_hours")
    assert result.billed_hours == int(result.raw_hours.to_integral_value(rounding="ROUND_CEILING"))
    assert result.fee == D(result.billed_hours) * D(150)
