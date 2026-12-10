from decimal import Decimal as D

from app.offer_templates.contracts import QuoteRequest, Scenario
from app.offer_templates.software_development.quote import calculate_quote
from app.offer_templates.software_development.risk import evaluate_risk
from tests.sd_fixtures import costs, hoyack_config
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
    assert res[0].recurring_monthly_revenue == D("6000") and res[0].recurring_monthly_cost == D(100) * D(90)
    assert res[1].recurring_monthly_revenue == D("5400.00") or res[1].recurring_monthly_revenue == D("5400")
    assert evaluate_risk(quote, request, config, cost, []).break_even_monthly_labor_hours is None
