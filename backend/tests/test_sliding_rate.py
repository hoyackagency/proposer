"""Sliding capacity rate engine: workbook parity (pricing-engine spec sections 3-5.3, 10)."""

import copy
import pickle
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.services.pricing.sliding_rate import (
    ADD_RESOURCES,
    CapacityPlan,
    SlidingRateError,
    budget_rate,
    coordination_factor,
    core_unit,
    cost,
    load_plan,
    money,
    p_star,
    quote,
    rate,
    retainer_rate,
    roundup,
    single_milestone,
    standard_unit,
)

PLAN = load_plan()
D = Decimal

# (scope hours, resources, floor weeks, tier, terms, u, unit, fee) from the Sliding Rate tab.
WORKBOOK = [
    ("100", 2, "2", "core", "standard", "0.7491", "155", "16275.00"),
    ("325", 1, "13", "core", "standard", "0.7471", "155", "50375.00"),
    ("2000", 3, None, "core", "standard", "0.8500", "148", "325600.00"),
    ("5", 1, "1", "core", "standard", "0.6208", "186", "930.00"),
    ("400", 1, None, "core", "standard", "0.7780", "153", "61200.00"),
    ("400", 2, None, "core", "standard", "0.8137", "150", "63000.00"),
    ("400", 4, None, "core", "standard", "0.8413", "148", "68080.00"),
    ("400", 2, None, "premium", "standard", "0.8137", "180", "75600.00"),
    ("400", 2, None, "core", "net45", "0.8137", "153", "64260.00"),
]


def test_plan_loads_canonical_rounded_constants() -> None:
    assert PLAN.F == D("50071.84") and PLAN.C == D("554.32")
    assert p_star(PLAN, PLAN.u_base).quantize(D("0.0001")) == D("154.4292")
    assert standard_unit(PLAN) == D("155")
    assert cost(PLAN, D("0.75")).quantize(D("0.0001")) == D("126.6320")


def test_plan_survives_copy_and_pickle() -> None:
    assert copy.copy(PLAN).F == PLAN.F
    assert copy.deepcopy(PLAN).F == PLAN.F
    assert pickle.loads(pickle.dumps(PLAN)).F == PLAN.F


@pytest.mark.parametrize(("scope", "r", "weeks", "tier", "terms", "u", "unit", "fee"), WORKBOOK)
def test_workbook_scenarios(scope, r, weeks, tier, terms, u, unit, fee) -> None:
    q = rate(D(scope), CapacityPlan(resources=r, payment_terms=terms), PLAN, floor_weeks=D(weeks) if weeks else None)
    assert q.utilization.u.quantize(D("0.0001")) == D(u)
    got_unit = q.premium_unit if tier == "premium" else q.core_unit
    assert got_unit == D(unit)
    assert money(got_unit * q.billed_hours) == D(fee)


def test_canonical_constant_boundary_case() -> None:
    q = rate(D("150"), CapacityPlan(hours_per_resource_week=D("24")), PLAN)
    assert q.utilization.u.quantize(D("0.0001")) == D("0.7179")
    assert q.core_unit == D("162")
    assert money(q.core_unit * q.billed_hours) == D("24300.00")


def test_roundup_rounds_to_nine_places_before_the_ceiling() -> None:
    assert roundup(D("154.0000000004")) == D("154")
    assert roundup(D("154.0000000006")) == D("155")
    assert roundup(D("154.4292")) == D("155")


def test_surcharges_and_premium() -> None:
    u = D("0.8137")
    assert core_unit(PLAN, u, "net30") >= core_unit(PLAN, u, "standard")
    assert core_unit(PLAN, u, "prepaid") == core_unit(PLAN, u, "standard")


def test_pace_above_maximum_is_infeasible_not_priced_silently() -> None:
    q = rate(D("400"), CapacityPlan(hours_per_resource_week=D("36")), PLAN)
    assert q.feasible is False and "add resources" in q.advice
    assert rate(D("400"), CapacityPlan(hours_per_resource_week=D("34")), PLAN).feasible is True


def test_one_coordination_factor_and_one_add_resources_advice() -> None:
    # Pricing-engine 5.1 and 5.4: one factor, 1 + 0.05 x (R - 1), for billed hours and for the fee, so the fee of a
    # job without milestones is money(unit x billed hours) at every R.
    assert [coordination_factor(PLAN, r) for r in (1, 2, 3, 5)] == [D("1"), D("1.05"), D("1.10"), D("1.20")]
    for resources in (1, 2, 3, 4):
        r = rate(D("400"), CapacityPlan(resources=resources), PLAN)
        assert r.billed_hours == D("400") * coordination_factor(PLAN, resources)
        assert quote(single_milestone(D("400")), CapacityPlan(resources=resources), PLAN).fee.subtotal == money(r.core_unit * r.billed_hours)
    assert ADD_RESOURCES == "add resources"
    assert rate(D("400"), CapacityPlan(hours_per_resource_week=D("36")), PLAN).advice == (
        "add resources: the pace is above the maximum hours per resource per week")
    budget = "add resources: the budget buys more hours per resource than the maximum pace"
    assert budget_rate(D("1294.4"), CapacityPlan(weekly_budget=D("10000")), PLAN).advice == budget
    assert retainer_rate(D("10000"), 1, D("26"), PLAN).advice == budget


def test_more_than_four_resources_is_flagged_for_owner_review() -> None:
    """Planning-suite 6.4.1: the ISBSG row is held at 1-4; a larger team is flagged, not repriced."""
    assert rate(D("400"), CapacityPlan(resources=4), PLAN).flags == ()
    assert rate(D("400"), CapacityPlan(resources=5), PLAN).flags == ("team_over_4",)


def test_zero_scope_is_refused_not_a_decimal_crash() -> None:
    with pytest.raises(SlidingRateError, match="greater than 0"):
        rate(D("0"), CapacityPlan(), PLAN)


def test_capacity_plan_validation() -> None:
    assert CapacityPlan(weekly_budget=D("3000")).hours_per_resource_week is None
    for bad in ({"resources": 0}, {"hours_per_resource_week": D("0")}, {"weekly_budget": D("-1")},
                {"hours_per_resource_week": D("30"), "weekly_budget": D("3000")}, {"hours_per_resource_week": None},
                {"payment_terms": "net90"}):
        with pytest.raises(ValidationError):
            CapacityPlan(**bad)
