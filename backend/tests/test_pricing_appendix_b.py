"""Appendix B end to end, anti-gaming properties and client leakage (planning-suite 9; pricing-engine 5.7, 7.2, 10)."""

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from app.estimation.engine.changes import change_order_hours
from app.estimation.engine.estimate import EstimateOptions, build_estimate
from app.estimation.registry import registry
from app.services.pricing.sliding_rate import (
    INTERNAL_KEYS,
    CapacityPlan,
    SlidingRateError,
    budgetary_range,
    capacity_menu,
    change_order_price,
    cost,
    load_plan,
    m_role,
    milestone_inputs,
    p_star,
    pricing_documents,
    quote,
    rate,
    single_milestone,
)
from estimation_fixtures import appendix_b

REG = registry()
PLAN = load_plan()
D = Decimal


def _estimate(state: str = "rc"):
    requirements, fl, classes = appendix_b()
    return build_estimate(requirements, fl, classes, REG, EstimateOptions(priced_state=state))


def _quote(est, resources: int = 1):
    return quote(milestone_inputs(est.displayed_milestone_requirements(70)), CapacityPlan(resources=resources), PLAN,
                 m_role=m_role(est.role_hours, PLAN))


@pytest.mark.parametrize(("resources", "u", "unit", "weeks", "ms", "fee"), [
    (1, "0.7953", "148", "43.15", ["73733.60", "81414.80", "36422.80"], "191571.20"),
    (2, "0.8281", "146", "22.65", ["76374.06", "84330.33", "37727.13"], "198431.52"),
    (3, "0.8500", "145", "15.82", ["79462.90", "87740.95", "39252.95"], "206456.80"),
])
def test_appendix_b_price_from_the_estimate(resources, u, unit, weeks, ms, fee) -> None:
    est = _estimate()
    assert m_role(est.role_hours, PLAN).quantize(D("0.00001")) == D("0.97983")
    q = _quote(est, resources)
    assert q.rate.utilization.u.quantize(D("0.0001")) == D(u)
    assert q.rate.core_unit == D(unit)
    assert q.rate.weeks.quantize(D("0.01")) == D(weeks)
    assert list(q.fee.milestone_prices.values()) == [D(x) for x in ms]
    assert q.fee.fee == D(fee)
    assert q.fee.minimum_fee_line == 0


def test_appendix_b_risk_premium_and_change_orders() -> None:
    est = _estimate()
    unit = _quote(est).rate.core_unit
    assert ((est.totals[70] - est.mean_hours).quantize(D("0.01")) * unit) == D("20785.12")
    r = REG["ai.r.anchor"]
    eligible = change_order_hours(D("4.6"), est.pdr.p50, "new_development", (), r, "rc", 70, REG)
    ineligible = change_order_hours(D("4.6"), est.pdr.p50, "new_development", (), D(0), "rc", 70, REG)
    assert change_order_price(eligible, 1, unit, PLAN) == D("5120.80")
    assert change_order_price(ineligible, 1, unit, PLAN) == D("5949.60")


def test_appendix_b_capacity_schedule_at_one_engineer() -> None:
    est = _estimate()
    weeks = {p: rate(est.displayed[p].total, CapacityPlan(), PLAN).weeks.quantize(D("0.1"), rounding="ROUND_HALF_UP") for p in (50, 70, 80)}
    assert weeks == {50: D("36.6"), 70: D("43.1"), 80: D("47.7")}


def test_initial_concept_gets_a_budgetary_range_never_a_price() -> None:
    requirements, fl, classes = appendix_b()
    ic = build_estimate(requirements, fl, classes, REG, EstimateOptions(priced_state="ic", percentiles=(20, 50, 80)))
    budget = budgetary_range(ic.displayed[20].total, ic.displayed[80].total, PLAN)
    assert (budget.low_hours, budget.high_hours, budget.standard_unit) == (D("441.2"), D("2725.2"), D("155"))
    assert (budget.low, budget.high, budget.label) == (D("68386.00"), D("422406.00"), "budgetary")
    priced_ic = quote(milestone_inputs(ic.displayed_milestone_requirements(80)), CapacityPlan(), PLAN)
    with pytest.raises(SlidingRateError, match="Initial Concept"):
        pricing_documents({"ic": priced_ic}, PLAN)
    client, _ = pricing_documents({}, PLAN, budgetary=budget)
    assert client["quotes"] == {} and client["budgetary"]["label"] == "budgetary"


def test_dual_state_pricing_documents_and_leakage() -> None:
    estimates = {"apd": _estimate("apd"), "rc": _estimate("rc")}
    quotes = {state: _quote(est) for state, est in estimates.items()}
    menus = {
        state: capacity_menu(milestone_inputs(est.displayed_milestone_requirements(70)), PLAN, depth="full",
                             m_role=m_role(est.role_hours, PLAN), requested=CapacityPlan(weekly_budget=D("5000")))
        for state, est in estimates.items()
    }
    client, internal = pricing_documents(quotes, PLAN, menus_by_state=menus)
    assert set(client["quotes"]) == {"apd", "rc"}
    assert client["quotes"]["rc"]["fee"] == "191571.20"
    assert D(client["quotes"]["apd"]["fee"]) > D(client["quotes"]["rc"]["fee"])
    assert [row["option_id"] for row in client["quotes"]["rc"]["menu"]] == ["R1", "R2", "R3", "budget"]
    assert client["quotes"]["rc"]["menu"][0]["quote"]["fee"] == "191571.20"

    def keys(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                yield k
                yield from keys(v)
        elif isinstance(obj, list):
            for v in obj:
                yield from keys(v)

    assert set(keys(client)) & INTERNAL_KEYS == set()
    text = json.dumps(client)
    for secret in ("50071.84", "2574.14", "25644.63", "554.32"):
        assert secret not in text
    assert set(internal["quotes"]["rc"]["internal"]) >= {"margin", "gross_margin", "stress_margin", "m_u", "m_eff", "advisory_flags"}
    projected = {row["id"] for row in REG.client_projection()}
    assert {"plan.v1_4.F", "plan.v1_4.V", "plan.v1_4.D_fix", "plan.v1_4.C", "plan.v1_4.m_b", "plan.v1_4.k"} & projected == set()
    assert "plan.v1_4.w_fill" in projected


def _fee(hours, resources=1, **kw) -> Decimal:
    return quote(single_milestone(D(hours)), CapacityPlan(resources=resources, **kw), PLAN).fee.fee


def test_splitting_a_job_never_lowers_the_total() -> None:
    for a in range(10, 1500, 70):
        for b in range(10, 1500, 110):
            assert _fee(a) + _fee(b) >= _fee(a + b)


def test_none_is_never_cheaper_and_more_engineers_never_lower_the_fee() -> None:
    for hours in range(10, 3001, 37):
        for resources in range(1, 6):
            assert rate(D(hours), CapacityPlan(resources=resources, commitment="none"), PLAN).core_unit >= rate(D(hours), CapacityPlan(resources=resources), PLAN).core_unit
            assert _fee(hours, resources + 1) >= _fee(hours, resources)


def test_price_monotone_in_scale_and_margin_non_decreasing_above_base() -> None:
    previous_price, previous_margin = None, None
    u = PLAN.u_min
    while u <= PLAN.u_max:
        price = p_star(PLAN, u)
        margin = 1 - cost(PLAN, u) / price
        assert margin >= PLAN.m_b - D("1E-20")
        if previous_price is not None:
            assert price <= previous_price
            assert margin >= previous_margin - D("1E-20")
        previous_price, previous_margin = price, margin
        u += D("0.0025")
