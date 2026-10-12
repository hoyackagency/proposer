"""Role mix, fee per milestone per R-id tier, minimum fee and change orders (pricing-engine spec 5.3-5.4, 5.7)."""

from decimal import Decimal

import pytest

from app.services.pricing.sliding_rate import (
    CapacityPlan,
    MilestoneInput,
    RequirementHours,
    SlidingRateError,
    budget_quote,
    money,
    change_order_price,
    compute_fee,
    load_plan,
    m_role,
    milestone_inputs,
    quote,
    rate,
    removal_credit_after_start,
    single_milestone,
)

PLAN = load_plan()
D = Decimal
APPENDIX_B_ROLE_HOURS = {  # base (P50) activity hours by K-ROLE-MAP role, Appendix B (to 1e-10 h)
    "project_management": D("99.6405194805"),
    "senior": D("369.7291209805"),
    "engineer_qa": D("516.4443177127"),
    "devops": D("110.7116883117"),
}
P70 = [("M1", [("R-001", D("177.9")), ("R-002", D("320.3"))]), ("M2", [("R-003", D("275.1")), ("R-004", D("275.0"))]), ("M3", [("R-005", D("246.1"))])]


def test_standard_mix_is_exactly_one() -> None:
    standard = {"project_management": D("10"), "senior": D("30"), "engineer_qa": D("40"), "devops": D("20")}
    assert m_role(standard, PLAN) == D(1)


def test_appendix_b_role_mix() -> None:
    assert m_role(APPENDIX_B_ROLE_HOURS, PLAN).quantize(D("0.00001")) == D("0.97983")
    with pytest.raises(SlidingRateError):
        m_role({}, PLAN)


def test_appendix_b_fee_at_one_engineer() -> None:
    q = quote(milestone_inputs(P70), CapacityPlan(), PLAN, m_role=m_role(APPENDIX_B_ROLE_HOURS, PLAN))
    assert q.rate.core_unit == D("148")
    assert q.fee.milestone_prices == {"M1": D("73733.60"), "M2": D("81414.80"), "M3": D("36422.80")}
    assert q.fee.fee == D("191571.20")
    assert q.fee.minimum_fee_line == D("0")


def test_premium_requirements_use_the_premium_unit_on_their_hours_only() -> None:
    ms = milestone_inputs(P70, premium_r_ids=frozenset({"R-005"}))
    q = quote(ms, CapacityPlan(), PLAN)
    assert q.rate.premium_unit == D("182")  # ROUNDUP(151 x 1.2), standard mix at 1 engineer
    assert q.fee.milestone_prices["M3"] == D("246.1") * D("182")
    assert q.fee.milestone_prices["M1"] == D("498.2") * q.rate.core_unit


def test_premium_tiering_is_per_requirement_inside_a_mixed_milestone() -> None:
    # Pricing-engine 3 and 5.4: the premium unit applies to that R-id's hours only. M2 mixes core R-003 with
    # premium R-004, so it is 275.1 h x $151 + 275.0 h x $182, not 550.1 h at the premium unit ($100,118.20).
    q = quote(milestone_inputs(P70, premium_r_ids=frozenset({"R-004", "R-005"})), CapacityPlan(), PLAN)
    assert (q.rate.core_unit, q.rate.premium_unit) == (D("151"), D("182"))
    assert q.fee.milestone_prices["M2"] == D("275.1") * D("151") + D("275.0") * D("182") == D("91590.10")
    assert q.fee.milestone_prices == {"M1": D("498.2") * D("151"), "M2": D("91590.10"), "M3": D("246.1") * D("182")}
    assert q.fee.fee == D("211608.50")


def test_half_cent_ties_round_up() -> None:
    # Pricing-engine 5: with the standard mix at 2 engineers the unit is $149, and
    # M2 = 550.1 x 1.05 x 149 = 86,063.145 and M3 = 246.1 x 1.05 x 149 = 38,502.345 are exact half-cent ties.
    q = quote(milestone_inputs(P70), CapacityPlan(resources=2), PLAN)
    assert q.rate.core_unit == D("149")
    assert (q.fee.milestone_prices["M2"], q.fee.milestone_prices["M3"]) == (D("86063.15"), D("38502.35"))
    single = quote([MilestoneInput("M2", (RequirementHours("R-003", D("550.1")),))], CapacityPlan(resources=2), PLAN)
    assert single.fee.milestone_prices["M2"] == money(single.rate.core_unit * D("577.605"))


def test_minimum_fee_is_a_hard_term() -> None:
    q = quote(single_milestone(D("5")), CapacityPlan(), PLAN)
    assert q.fee.subtotal == D("5") * q.rate.core_unit
    assert q.fee.minimum_fee_line == D("10") * q.rate.core_unit - q.fee.subtotal
    assert q.fee.fee == D("10") * q.rate.core_unit


def test_change_orders_match_appendix_b() -> None:
    assert change_order_price(D("34.62803424954591743347221643"), 1, D("148"), PLAN) == D("5120.80")
    assert change_order_price(D("40.18321372350766706806516401"), 1, D("148"), PLAN) == D("5949.60")
    assert change_order_price(D("10"), 2, D("146"), PLAN) == D("10.5") * D("146")


def test_removal_after_work_started_credits_only_the_unworked_part() -> None:
    credit = change_order_price(D("34.62803424954591743347221643"), 1, D("148"), PLAN)
    assert removal_credit_after_start(credit, D("10"), D("148")) == D("3640.80")
    assert removal_credit_after_start(credit, D("40"), D("148")) == D("0")


def test_quote_refuses_infeasible_pace_and_budget_plans() -> None:
    with pytest.raises(SlidingRateError, match="add resources"):
        quote(single_milestone(D("400")), CapacityPlan(hours_per_resource_week=D("40")), PLAN)
    with pytest.raises(SlidingRateError, match="budget_quote"):
        quote(single_milestone(D("400")), CapacityPlan(weekly_budget=D("3000")), PLAN)


def test_milestones_need_hours_and_requirements_cannot_be_negative() -> None:
    # A zero-hour milestone would issue a $0.00 balance invoice, or -$0.01 when it is last and absorbs the cents.
    budget = CapacityPlan(weekly_budget=D("5000"))
    zero = milestone_inputs([("M1", [("R-001", D("100.3"))]), ("M2", [("R-002", D("77.7"))]), ("M3", [("R-003", D("0"))])])
    negative = milestone_inputs([("M1", [("R-001", D("100")), ("R-002", D("-10"))])])
    for milestones, culprit in ((zero, "M3"), (negative, "R-002")):
        with pytest.raises(SlidingRateError, match=culprit):
            compute_fee(milestones, rate(D("178"), CapacityPlan(), PLAN), 1, PLAN)
        with pytest.raises(SlidingRateError, match=culprit):
            quote(milestones, CapacityPlan(), PLAN)
        with pytest.raises(SlidingRateError, match=culprit):
            budget_quote(milestones, budget, PLAN)
    # A zero-hour R-id inside a milestone that has hours is still priced (it adds nothing).
    q = quote(milestone_inputs([("M1", [("R-001", D("100")), ("R-002", D("0"))])]), CapacityPlan(), PLAN)
    assert q.fee.milestone_prices == {"M1": D("100") * q.rate.core_unit}


def test_duplicate_milestone_ids_are_refused() -> None:
    # A repeated id would overwrite the earlier milestone's price: 100 h + 200 h at $154 would bill $30,800, not $46,200.
    dup = milestone_inputs([("M1", [("R-001", D("100"))]), ("M1", [("R-002", D("200"))])])
    with pytest.raises(SlidingRateError, match="duplicate milestone id"):
        compute_fee(dup, rate(D("300"), CapacityPlan(), PLAN), 1, PLAN)
    with pytest.raises(SlidingRateError, match="duplicate milestone id"):
        quote(dup, CapacityPlan(), PLAN)
    with pytest.raises(SlidingRateError, match="duplicate milestone id"):
        budget_quote(dup, CapacityPlan(weekly_budget=D("5000")), PLAN)
