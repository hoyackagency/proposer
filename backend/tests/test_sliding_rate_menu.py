"""Budget mode, retainer, variants and the capacity menu (pricing-engine spec 5.6, 6, 10)."""

from decimal import Decimal

import pytest

from app.services.pricing.sliding_rate import (
    CapacityPlan,
    SlidingRateError,
    budget_quote,
    capacity_menu,
    load_plan,
    money,
    rate,
    retainer_rate,
    single_milestone,
)

PLAN = load_plan()
D = Decimal
SCOPE = D("1294.4")


def test_retainer_workbook_scenario() -> None:
    r = retainer_rate(D("1000"), 1, D("26"), PLAN)
    assert r.utilization.u.quantize(D("0.0001")) == D("0.6434")
    assert r.core_unit == D("179")
    assert money(r.core_unit * r.billed_hours) == D("26000.00")
    assert r.flags == ()


def test_budget_mode_matches_section_10() -> None:
    low = budget_quote(single_milestone(SCOPE), CapacityPlan(weekly_budget=D("3000")), PLAN)
    assert (low.rate.hours_per_week.quantize(D("0.01")), low.rate.core_unit) == (D("19.35"), D("155"))
    assert low.rate.weeks.quantize(D("1")) == D("67")
    high = budget_quote(single_milestone(SCOPE), CapacityPlan(weekly_budget=D("5000")), PLAN)
    assert (high.rate.hours_per_week.quantize(D("0.01")), high.rate.core_unit) == (D("33.11"), D("151"))
    assert high.rate.weeks.quantize(D("1")) == D("39")


def test_budget_floor_binding_slows_the_pace_and_reprices() -> None:
    q = budget_quote(single_milestone(SCOPE), CapacityPlan(weekly_budget=D("5000")), PLAN, floor_weeks=D("60"))
    assert q.rate.weeks == D("60")
    assert q.rate.hours_per_week == SCOPE / D("60")
    assert q.rate.core_unit > D("151")


def test_budget_above_the_maximum_pace_is_refused_and_shown_as_an_unselectable_row() -> None:
    # $10,000 a week on one resource buys about 66 h/week, above the 34 h maximum pace.
    with pytest.raises(SlidingRateError, match="add resources"):
        budget_quote(single_milestone(SCOPE), CapacityPlan(weekly_budget=D("10000")), PLAN)
    rows = capacity_menu(single_milestone(SCOPE), PLAN, depth="estimate", requested=CapacityPlan(weekly_budget=D("10000")))
    assert [r.option_id for r in rows] == ["R1", "budget"]
    assert rows[1].quote is None and rows[1].selectable is False and "add resources" in rows[1].advice


def test_retainer_unit_equals_capacity_block_unit_at_the_same_hours() -> None:
    r = retainer_rate(D("1000"), 1, D("26"), PLAN)
    block = rate(r.billed_hours, CapacityPlan(hours_per_resource_week=r.hours_per_week), PLAN)
    assert block.core_unit == r.core_unit


def test_infeasible_retainer_carries_add_resources_advice() -> None:
    # A $10,000 weekly retainer on one resource buys about 67 h/week, above the 34 h maximum pace.
    over = retainer_rate(D("10000"), 1, D("26"), PLAN)
    assert over.feasible is False
    assert over.advice is not None and over.advice.startswith("add resources")
    assert retainer_rate(D("1000"), 1, D("26"), PLAN).advice is None


def test_standard_mix_variants() -> None:
    two_none = rate(SCOPE, CapacityPlan(resources=2, commitment="none"), PLAN)
    two_net30 = rate(SCOPE, CapacityPlan(resources=2, payment_terms="net30"), PLAN)
    one = rate(SCOPE, CapacityPlan(), PLAN)
    assert (two_none.core_unit, two_net30.core_unit, one.premium_unit) == (D("152"), D("151"), D("182"))


def test_menu_offers_one_engineer_only_at_estimate_depth() -> None:
    rows = capacity_menu(single_milestone(SCOPE), PLAN, depth="estimate")
    assert [r.option_id for r in rows] == ["R1"]
    assert rows[0].selectable and rows[0].quote.rate.core_unit == D("151")
    requested = capacity_menu(single_milestone(SCOPE), PLAN, depth="estimate", requested=CapacityPlan(resources=2))
    assert requested[-1].option_id == "requested" and requested[-1].selectable is False
    assert "full depth" in requested[-1].advice


def test_full_depth_menu_rows_hiring_and_budget() -> None:
    rows = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", available_resources=2,
                         requested=CapacityPlan(weekly_budget=D("5000")))
    assert [r.option_id for r in rows] == ["R1", "R2", "R3", "budget"]
    assert [r.subject_to_hiring for r in rows] == [False, False, True, False]
    assert rows[2].selectable is False and "owner approval" in rows[2].advice
    assert [r.quote.rate.weeks.quantize(D("0.01")) for r in rows[:3]] == [D("43.15"), D("22.65"), D("15.82")]
    assert rows[0].vs_standard_pct == D("-2.6")
    assert rows[0].fee_per_block == money(rows[0].quote.fee.fee / 22)
    assert rows[3].quote.rate.core_unit == D("151")


def test_requested_row_equal_to_a_default_is_not_repeated() -> None:
    rows = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", requested=CapacityPlan(resources=2))
    assert [r.option_id for r in rows] == ["R1", "R2", "R3"]


def test_more_than_four_resources_needs_owner_review_in_the_menu() -> None:
    rows = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", requested=CapacityPlan(resources=5))
    assert rows[-1].option_id == "requested" and rows[-1].quote.rate.flags == ("team_over_4",)
    assert rows[-1].selectable is False and "owner review" in rows[-1].advice
    assert all(r.selectable for r in rows[:3])


def test_critical_path_floor_lowers_utilization_and_raises_the_unit() -> None:
    rows = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", floor_weeks={3: D("30")})
    free = rate(SCOPE, CapacityPlan(resources=3), PLAN)
    assert rows[2].quote.rate.weeks == D("30")
    assert rows[2].quote.rate.core_unit > free.core_unit
