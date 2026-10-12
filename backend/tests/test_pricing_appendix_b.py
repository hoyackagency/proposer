"""Appendix B end to end, anti-gaming properties and client leakage (planning-suite 9; pricing-engine 5.7, 7.2, 10)."""

import json
from decimal import Decimal

import pytest

import app.services.pricing.sliding_rate as sliding_rate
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
    internal_view,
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
CLIENT_QUOTE_KEYS = frozenset({
    "plan_version", "capacity", "scope_hours", "billed_hours", "weeks", "hours_per_week", "fill", "scale", "term",
    "utilization", "m_role", "standard_unit", "unit", "premium_unit", "milestone_prices", "minimum_fee_line", "fee",
    "flags", "invoices",
})
CLIENT_MENU_ROW_KEYS = frozenset({"option_id", "capacity", "selectable", "subject_to_hiring", "advice", "vs_standard_pct", "fee_per_block", "quote"})
CLIENT_CAPACITY_KEYS = frozenset({"resources", "hours_per_resource_week", "weekly_budget", "commitment", "payment_terms", "invoice_schedule"})
CLIENT_INVOICE_KEYS = frozenset({"label", "amount", "due"})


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
    # The guard is an allow-list, so no spelling of the state gets a price (planning-suite 6.7.2, 9.1).
    for key in ("ic", "IC", "initial_concept", "Initial Concept"):
        with pytest.raises(SlidingRateError, match="Initial Concept"):
            pricing_documents({key: priced_ic}, PLAN)
        with pytest.raises(SlidingRateError, match="Initial Concept"):
            pricing_documents({"rc": priced_ic, key: priced_ic}, PLAN)
        with pytest.raises(SlidingRateError, match="Initial Concept"):
            pricing_documents({"rc": priced_ic}, PLAN, menus_by_state={key: []})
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

    # The allow-list is written out here, independent of the module's INTERNAL_KEYS: a new key in client
    # output fails this test until it is added on purpose (pricing-engine 7.2).
    assert set(client) == {"plan_version", "quotes"}

    def check_quote(view) -> None:
        assert set(view) == CLIENT_QUOTE_KEYS
        assert set(view["capacity"]) == CLIENT_CAPACITY_KEYS
        assert set(view["milestone_prices"]) == {"M1", "M2", "M3"}
        assert set(view["invoices"]) == {"cadence", "milestone"}
        assert all(set(invoice) == CLIENT_INVOICE_KEYS for invoices in view["invoices"].values() for invoice in invoices)

    for view in client["quotes"].values():
        assert set(view) == CLIENT_QUOTE_KEYS | {"menu"}
        check_quote({k: v for k, v in view.items() if k != "menu"})
        for row in view["menu"]:
            assert set(row) == CLIENT_MENU_ROW_KEYS and set(row["capacity"]) == CLIENT_CAPACITY_KEYS
            check_quote(row["quote"])
    assert set(keys(client)) & INTERNAL_KEYS == set()
    text = json.dumps(client)
    for secret in ("50071.84", "2574.14", "25644.63", "554.32"):
        assert secret not in text
    # No owner-only value reaches pricing.json under any key: every internal_view value, for each quote and
    # each menu row's quote, is absent from the client JSON as a string token.
    owner_quotes = [*quotes.values(), *(row.quote for rows in menus.values() for row in rows)]
    assert len(owner_quotes) == 10
    for q in owner_quotes:
        view = internal_view(q, PLAN)
        assert set(view) == INTERNAL_KEYS
        for value in [v for k, v in view.items() if k != "advisory_flags"] + view["advisory_flags"]:
            assert json.dumps(value) not in text
    for state in ("apd", "rc"):
        assert set(internal["quotes"][state]) == {"client", "internal"}
        assert internal["quotes"][state]["internal"] == internal_view(quotes[state], PLAN)
    projected = {row["id"] for row in REG.client_projection()}
    assert {"plan.v1_4.F", "plan.v1_4.V", "plan.v1_4.D_fix", "plan.v1_4.C", "plan.v1_4.m_b", "plan.v1_4.k"} & projected == set()
    assert "plan.v1_4.w_fill" in projected


def test_pricing_documents_accept_only_the_engine_state_vocabulary() -> None:
    # Planning-suite 4.1 and 6.7.2: priced_state is a recorded state (apd, rc, uid) or rc_on_signature.
    q = quote(single_milestone(D("400")), CapacityPlan(), PLAN)
    for state in ("apd", "rc", "uid", "rc_on_signature"):
        client, internal = pricing_documents({state: q}, PLAN, menus_by_state={state: []})
        assert set(client["quotes"]) == set(internal["quotes"]) == {state}
    for key in ("bogus", "RC", "rc ", ""):
        with pytest.raises(SlidingRateError, match="unknown maturity state"):
            pricing_documents({key: q}, PLAN)
        with pytest.raises(SlidingRateError, match="unknown maturity state"):
            pricing_documents({"rc": q}, PLAN, menus_by_state={key: []})


@pytest.mark.parametrize("where", ["top", "invoice", "menu_row"])
def test_pricing_documents_refuse_an_internal_key_anywhere_in_client_output(monkeypatch, where: str) -> None:
    # Pricing-engine 7.2 at run time: pricing.json never carries an INTERNAL_KEYS field, at any depth.
    q = quote(single_milestone(D("400")), CapacityPlan(), PLAN)
    client_view, menu_row_view = sliding_rate.client_view, sliding_rate.menu_row_view

    def leaky_client_view(quote_, plan):
        view = client_view(quote_, plan)
        if where == "top":
            view["margin"] = "0.1907"
        elif where == "invoice":
            view["invoices"]["cadence"][0]["cost_per_hour"] = "119.77"
        return view

    def leaky_menu_row_view(row, plan):
        view = menu_row_view(row, plan)
        if where == "menu_row":
            view["m_eff"] = "0.2068"
        return view

    monkeypatch.setattr(sliding_rate, "client_view", leaky_client_view)
    monkeypatch.setattr(sliding_rate, "menu_row_view", leaky_menu_row_view)
    menu = capacity_menu(single_milestone(D("400")), PLAN, depth="estimate")
    with pytest.raises(SlidingRateError, match="internal"):
        pricing_documents({"rc": q}, PLAN, menus_by_state={"rc": menu})


def test_internal_document_holds_a_copy_of_the_client_quote() -> None:
    # An in-place edit of pricing_internal.json must not reach pricing.json.
    q = quote(single_milestone(D("400")), CapacityPlan(), PLAN)
    client, internal = pricing_documents({"rc": q}, PLAN)
    embedded = internal["quotes"]["rc"]["client"]
    assert embedded == client["quotes"]["rc"] and embedded is not client["quotes"]["rc"]
    embedded["margin"] = internal["quotes"]["rc"]["internal"]["margin"]
    embedded["invoices"]["cadence"][0]["amount"] = "0.00"
    assert "margin" not in client["quotes"]["rc"]
    assert client["quotes"]["rc"]["invoices"]["cadence"][0]["amount"] != "0.00"


def test_internal_view_values_and_advisory_flags() -> None:
    # Pricing-engine 8, re-derived in exact rationals from 5.2-5.3 (not from the engine). Appendix B RC at one
    # engineer: u = 0.6 + 0.25 x (0.35 + 0.35 x 0.375 + 0.30) = 0.7953125, cost 119.77, unit 148 (M_role 0.97983).
    est = _estimate()
    assert internal_view(_quote(est), PLAN) == {
        "cost_per_hour": "119.77", "margin": "0.1907", "gross_margin": "0.5651", "stress_margin": "0.1393",
        "m_u": "0.2068", "m_eff": "0.2068", "advisory_flags": [], "distance_from_proven_price": "23",
    }
    # Net 60 adds the 3% surcharge: unit 153, m_eff = 1 - (1 - m_u) / 1.03.
    net60 = quote(milestone_inputs(est.displayed_milestone_requirements(70)), CapacityPlan(payment_terms="net60"), PLAN,
                  m_role=m_role(est.role_hours, PLAN))
    assert internal_view(net60, PLAN) == {
        "cost_per_hour": "119.77", "margin": "0.2172", "gross_margin": "0.5793", "stress_margin": "0.1674",
        "m_u": "0.2068", "m_eff": "0.2299", "advisory_flags": ["above_upwork_expert_top"], "distance_from_proven_price": "28",
    }
    # A 5 h job: unit 161, a subtotal of 5 units, under the 10-unit minimum engagement.
    small = internal_view(quote(single_milestone(D("5")), CapacityPlan(), PLAN), PLAN)
    assert (small["cost_per_hour"], small["margin"], small["stress_margin"]) == ("131.47", "0.1834", "0.1254")
    assert small["advisory_flags"] == ["below_minimum_engagement_suggest_bundling", "above_upwork_expert_top"]
    # An all-engineer/QA job: M_role = 0.83 / 0.997, unit 127 against a cost of 122.30, so both margin flags fire.
    qa = quote(single_milestone(D("400")), CapacityPlan(), PLAN, m_role=m_role({"engineer_qa": D("100")}, PLAN))
    low = internal_view(qa, PLAN)
    assert (low["cost_per_hour"], low["margin"], low["gross_margin"], low["stress_margin"]) == ("122.30", "0.0370", "0.4830", "-0.0258")
    assert low["advisory_flags"] == ["margin_below_survivable", "stress_margin_low"]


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
