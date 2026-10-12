"""Budget mode, retainer, variants and the capacity menu (pricing-engine spec 5.6, 6, 10)."""

from decimal import Decimal

import pytest

from app.services.pricing.sliding_rate import (
    CapacityPlan,
    SlidingRateError,
    budget_quote,
    budget_rate,
    capacity_menu,
    load_plan,
    money,
    quote,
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


@pytest.mark.parametrize("depth", ["Full", "full ", "Estimate", "estimate ", "", "deep"])
def test_unknown_menu_depth_is_refused(depth: str) -> None:
    # Any depth but "estimate" used to build the R2/R3 rows; only the two depths of section 5.1 exist.
    with pytest.raises(SlidingRateError, match="depth"):
        capacity_menu(single_milestone(SCOPE), PLAN, depth=depth)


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
    # Spec 5.1: each row's floor is critical-path hours / that row's own pace; 900 h at 30 h/week is 30 weeks.
    free = capacity_menu(single_milestone(SCOPE), PLAN, depth="full")
    rows = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", critical_path_hours=D("900"),
                         requested=CapacityPlan(resources=2, hours_per_resource_week=D("20")))
    assert rows[0].quote.rate == free[0].quote.rate  # R1 runs 43.15 weeks, longer than the 30-week floor
    for floored, unfloored in zip(rows[1:3], free[1:3]):
        assert floored.quote.rate.weeks == D("30")
        assert floored.quote.rate.utilization.u < unfloored.quote.rate.utilization.u
        assert floored.quote.rate.core_unit > unfloored.quote.rate.core_unit
    assert [r.quote.rate.core_unit for r in rows[:3]] == [D("151"), D("152"), D("153")]
    assert rows[3].option_id == "requested" and rows[3].quote.rate.weeks == D("45")  # 900 h at its own 20 h/week
    # The floor cannot bind at R = 1, because billed hours >= critical-path hours: even a fully sequential scope.
    whole = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", critical_path_hours=SCOPE)
    assert whole[0].quote.rate == free[0].quote.rate


def test_budget_row_floor_is_computed_at_the_budget_pace() -> None:
    # Spec 5.1 and 5.6 step 4: a budget row's floor is critical-path hours / the pace the budget buys,
    # never a default row's 30 h/week floor for the same R.
    budget = CapacityPlan(weekly_budget=D("5000"))
    one = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", critical_path_hours=SCOPE, requested=budget)
    row = one[-1].quote.rate
    assert one[-1].option_id == "budget" and row != one[0].quote.rate
    assert (row.hours_per_week.quantize(D("0.01")), row.core_unit, row.weeks.quantize(D("1"))) == (D("33.11"), D("151"), D("39"))
    assert row == budget_quote(single_milestone(SCOPE), budget, PLAN).rate
    two = CapacityPlan(resources=2, weekly_budget=D("8000"))
    rows = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", critical_path_hours=D("900"), requested=two)
    pace = budget_rate(SCOPE, two, PLAN).hours_per_week / 2  # 26.67 h per resource per week
    floored = rows[-1].quote.rate
    assert floored.weeks == D("900") / pace and floored.weeks.quantize(D("0.01")) == D("33.75")
    assert rows[1].quote.rate.weeks == D("30")  # the R2 default row's floor, at 30 h/week, is not reused
    assert floored.hours_per_week == floored.billed_hours / floored.weeks
    assert floored.core_unit == D("153")


def test_a_floor_cannot_rescue_a_budget_above_the_maximum_pace() -> None:
    # Spec 5.1: hpr > hpr_max is infeasible, and a budget's hpr is the pace it buys. $12,000 a week on two
    # resources buys about 40.54 h per resource, so no floor makes it feasible: a floor lowers the average
    # pace, not the pace the budget commits. Pace mode already judges the input pace this way.
    over = CapacityPlan(resources=2, weekly_budget=D("12000"))
    assert budget_rate(SCOPE, over, PLAN).hours_per_week / 2 > PLAN.hpr_max
    for floor in (D("22.20"), D("26.47"), D("40")):
        r = budget_rate(SCOPE, over, PLAN, floor_weeks=floor)
        assert r.feasible is False and r.advice is not None and r.advice.startswith("add resources")
        with pytest.raises(SlidingRateError, match="add resources"):
            budget_quote(single_milestone(SCOPE), over, PLAN, floor_weeks=floor)
    with pytest.raises(SlidingRateError, match="add resources"):
        quote(single_milestone(SCOPE), CapacityPlan(resources=2, hours_per_resource_week=D("40")), PLAN, floor_weeks=D("40"))


def test_over_pace_budget_row_stays_refused_when_a_critical_path_is_given() -> None:
    # Review probe: with a 900 h path this row was selectable at 22.20 weeks, $149 and $202,508.88, while a
    # 900 h chain at the 34 h maximum pace needs 26.47 weeks. A critical path must not turn a refusal into a row.
    over = CapacityPlan(resources=2, weekly_budget=D("12000"))
    for path in (None, D("900"), SCOPE):
        row = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", critical_path_hours=path, requested=over)[-1]
        assert row.option_id == "budget" and row.quote is None and row.selectable is False
        assert row.advice is not None and row.advice.startswith("add resources")
    # The floor cannot bind at R = 1 (spec 5.1), even for a fully sequential scope, so the full-depth
    # budget row is refused exactly as the estimate-depth one is.
    one = CapacityPlan(weekly_budget=D("12000"))
    full = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", critical_path_hours=SCOPE, requested=one)[-1]
    assert full == capacity_menu(single_milestone(SCOPE), PLAN, depth="estimate", requested=one)[-1]
    # Just under the maximum: $10,000 on two resources buys about 33.56 h per resource and stays a
    # selectable row, floored at 900 h / that pace.
    under = CapacityPlan(resources=2, weekly_budget=D("10000"))
    pace = budget_rate(SCOPE, under, PLAN).hours_per_week / 2
    assert pace <= PLAN.hpr_max
    row = capacity_menu(single_milestone(SCOPE), PLAN, depth="full", critical_path_hours=D("900"), requested=under)[-1]
    assert row.selectable is True and row.quote.rate.weeks == D("900") / pace
    assert row.quote.rate.weeks.quantize(D("0.01")) == D("26.82")
