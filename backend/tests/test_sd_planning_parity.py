"""The Decimal planning engine matches the legacy float calculator on a matrix of scopes, tiers, billing modes and factors."""
import itertools
from decimal import Decimal as D

import pytest

from app.offer_templates.shared import RuleError
from app.offer_templates.software_development.planning import price_planning
from app.schemas.planning import PlanningScopeInputs
from app.services.pricing.planning import (
    PlanningPricingError,
    PlanningRules,
    price_planning_scope,
)
from tests.sd_fixtures import hoyack_config

KINDS = ("greenfield", "brownfield", "audit")
TIERS = (None, "poc", "sprint", "program")
BILLING = ("catalog_tier", "actual_hours")
FACTORS = (5, 4, 3)
CEILINGS = (1000, 120)
SCOPES = {
    "small": dict(functional_areas=3, has_ux=False),
    "typical_saas": dict(functional_areas=12, has_ux=True, ux_views=14, prototype=True, external_integrations=4,
                         research_items=2, compliance_or_nfr=True),
    "large_existing": dict(functional_areas=30, has_ux=False, repos_or_locations=3, approx_loc_k=250),
}
COUNTS = ("functional_areas", "ux_views", "external_integrations", "research_items", "repos_or_locations", "approx_loc_k")
FLAGS = ("has_ux", "prototype", "client_hard_specs", "compliance_or_nfr")
CATALOG = hoyack_config(KINDS).planning
RATE = 150
MATRIX = list(itertools.product(KINDS, TIERS, BILLING, FACTORS, CEILINGS, SCOPES))


def d(value) -> D:
    return D(str(value))


def decimal_scope(inputs: PlanningScopeInputs) -> dict[str, D]:
    return {**{key: D(getattr(inputs, key)) for key in COUNTS}, **{key: D(int(getattr(inputs, key))) for key in FLAGS}}


def catalog_with(factor: int, ceiling: int):
    rules = CATALOG.rules.model_copy(update={"efficiency_factor": D(factor), "max_hours": ceiling})
    return CATALOG.model_copy(update={"rules": rules})


def legacy_rules(factor: int, ceiling: int) -> PlanningRules:
    rules = CATALOG.rules
    return PlanningRules(efficiency_factor=float(factor), sprint_hours=rules.sprint_hours, poc_floor_hours=rules.poc_floor_hours,
                         max_hours=ceiling, historical_fee_band=(0.0, 1e12), catalog_version=rules.catalog_version)


def test_matrix_size():
    assert len(MATRIX) == 432


@pytest.mark.parametrize("kind,tier,billing,factor,ceiling,scope_name", MATRIX)
def test_parity_with_legacy_calculator(kind, tier, billing, factor, ceiling, scope_name):
    inputs = PlanningScopeInputs(engagement_kind=kind, tier=tier, **SCOPES[scope_name])
    try:
        expected = price_planning_scope(inputs, billing_rate=RATE, rules=legacy_rules(factor, ceiling), billing=billing)
    except PlanningPricingError as error:
        message = str(error)
        with pytest.raises(RuleError) as raised:
            price_planning(catalog_with(factor, ceiling), decimal_scope(inputs), kind=kind, tier=tier, billing=billing, rate=D(RATE))
        assert raised.value.code == ("planning_over_ceiling" if "ceiling" in message else "scope_incoherent")
        return
    actual = price_planning(catalog_with(factor, ceiling), decimal_scope(inputs), kind=kind, tier=tier, billing=billing, rate=D(RATE))
    included = {line.key: line for line in actual.lines}
    assert set(included) == {i.key for i in expected.line_items if i.included}
    for legacy_line in expected.line_items:
        if legacy_line.included:
            assert included[legacy_line.key].hours == d(legacy_line.hours), legacy_line.key
            assert included[legacy_line.key].quantity == d(legacy_line.quantity), legacy_line.key
    assert actual.subtotal_hours == d(expected.subtotal_hours)
    assert actual.review_hours == d(expected.review_iteration_hours)
    assert actual.raw_hours == d(expected.raw_hours)
    assert actual.billed_hours == int(expected.billed_hours)
    assert actual.tier == expected.tier
    assert actual.tier_source == expected.tier_source
    assert actual.fee == d(expected.fixed_fee)
    assert actual.sprints == d(expected.sprints)
    assert actual.timeline_weeks == expected.timeline_weeks


def test_matrix_covers_prices_and_refusals():
    prices = refusals = 0
    for kind, tier, billing, factor, ceiling, scope_name in MATRIX:
        inputs = PlanningScopeInputs(engagement_kind=kind, tier=tier, **SCOPES[scope_name])
        try:
            price_planning_scope(inputs, billing_rate=RATE, rules=legacy_rules(factor, ceiling), billing=billing)
            prices += 1
        except PlanningPricingError:
            refusals += 1
    assert prices > 100 and refusals > 20
