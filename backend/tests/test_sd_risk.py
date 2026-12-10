from decimal import Decimal as D

from app.offer_templates.contracts import QuoteRequest, Scenario
from app.offer_templates.software_development.quote import calculate_quote
from app.offer_templates.software_development.risk import (
    RISK_ISSUE_CODES,
    evaluate_risk,
)
from tests.sd_fixtures import costs, hoyack_config, role_cost
from tests.test_sd_quote import BROWN, q


def _setup(**extra):
    config = hoyack_config()
    request = QuoteRequest(quantities=BROWN, selected_optional=["ongoing_engineering"], choices={"engagement_kind": "brownfield"}, **extra)
    cost = costs()
    return config, request, cost, calculate_quote(request, config, cost)


def test_no_scenarios_returns_none():
    config, request, cost, quote = _setup()
    assert evaluate_risk(quote, request, config, cost, []).scenarios == []


def test_labor_multiplier_lowers_margin_not_price():
    config, request, cost, quote = _setup()
    assert quote.state != "invalid" and any(l.key == "block:ongoing_engineering" for l in quote.lines)
    base, worse = evaluate_risk(quote, request, config, cost, [Scenario(name="base", labor_hours_multiplier=D(1)),
                                                               Scenario(name="worse", labor_hours_multiplier=D(2))]).scenarios
    assert worse.recurring_monthly_revenue == base.recurring_monthly_revenue
    assert worse.recurring_monthly_cost == base.recurring_monthly_cost * 2
    assert worse.blended_margin < base.blended_margin
    assert base.blended_margin == quote.internal.blended_margin


def test_monthly_labor_hours_replaces_block_hours():
    config, request, cost, quote = _setup()
    res = evaluate_risk(quote, request, config, cost, [Scenario(name="h", monthly_labor_hours=D(120))]).scenarios[0]
    assert res.recurring_monthly_cost == D(120) * D(90) and [i.code for i in res.issues] == ["scenario_loss"]
    both = evaluate_risk(quote, request, config, cost, [Scenario(name="b", monthly_labor_hours=D(1), labor_hours_multiplier=D(1))])
    assert both.scenarios[0].issues[0].code == "invalid_scenario"


def test_scenario_quantities_reprice():
    config, request, cost, quote = _setup()
    res = evaluate_risk(quote, request, config, cost, [
        Scenario(name="more", quantities={"expected_monthly_hours": q(100)}),
        Scenario(name="disc", discount_percent=D(10))]).scenarios
    assert res[0].recurring_monthly_revenue == D(6000) and res[0].recurring_monthly_cost == D(100) * D(90)
    assert res[1].recurring_monthly_revenue == D(5400) and res[1].recurring_monthly_cost == quote.internal.recurring_monthly_cost
    assert {i.code for r in res for i in r.issues} <= set(RISK_ISSUE_CODES) | {"discount_exceeds_maximum"}
    assert evaluate_risk(quote, request, config, cost, []).break_even_monthly_labor_hours is None


def test_unknown_block_cost_is_not_a_zero():
    _, request, _, _ = _setup()
    config = hoyack_config().model_copy(update={"policies": hoyack_config().policies.model_copy(update={"missing_cost": "warn"})})
    cost = costs(role_cost("delivery_lead"))  # no engineer cost: the block has none
    quote = calculate_quote(request, config, cost)
    for s in (Scenario(name="a", labor_hours_multiplier=D(2)), Scenario(name="b", monthly_labor_hours=D(80)), Scenario(name="c")):
        r = evaluate_risk(quote, request, config, cost, [s]).scenarios[0]
        assert r.blended_margin is None and r.recurring_monthly_revenue == D(6000)
        assert r.recurring_monthly_cost == quote.internal.recurring_monthly_cost


def test_monthly_hours_replace_block_hours_only_and_multiplier_scales_planning():
    config = hoyack_config()
    request = QuoteRequest(quantities={**BROWN, "repository_access": q(1), "tm_hours": q(10)}, selected_optional=["ongoing_engineering", "tm_engineering"],
                           choices={"engagement_kind": "brownfield"})
    cost = costs()
    quote = calculate_quote(request, config, cost)
    tm = next((l for l in quote.lines if l.key == "tm:tm_engineering"), None)
    block = next(l for l in quote.lines if l.key == "block:ongoing_engineering")
    plan = next(l for l in quote.lines if l.key == "planning_fee")
    hours = evaluate_risk(quote, request, config, cost, [Scenario(name="h", monthly_labor_hours=D(120))]).scenarios[0]
    base = evaluate_risk(quote, request, config, cost, [Scenario(name="x", labor_hours_multiplier=D(1))]).scenarios[0]
    assert hours.recurring_monthly_cost == D(120) * D(90)
    if tm is not None:  # time and materials cost stays as quoted: only the blended margin shows it
        other = sum(l.cost for l in quote.lines if l.included_in is None and not l.key.startswith("block:"))
        rev = sum(l.amount for l in quote.lines if l.included_in is None)
        assert hours.blended_margin == (rev - (hours.recurring_monthly_cost + other)) / rev
    double = evaluate_risk(quote, request, config, cost, [Scenario(name="d", labor_hours_multiplier=D(2))]).scenarios[0]
    total = sum(l.cost for l in quote.lines if l.included_in is None)
    rev = sum(l.amount for l in quote.lines if l.included_in is None)
    assert plan.cost > 0 and double.blended_margin == (rev - 2 * total) / rev and double.recurring_monthly_revenue == block.amount
    assert base.blended_margin == quote.internal.blended_margin
