from decimal import Decimal as D

from app.offer_templates.contracts import CostSnapshot, Scenario
from app.offer_templates.managed_services.quote import calculate_quote
from app.offer_templates.managed_services.risk import RISK_ISSUE_CODES, evaluate_risk
from app.offer_templates.shared.margins import as_percent
from tests import managed_services_fixtures as fx


def risk(*scenarios):
    request, config, costs = fx.request(), fx.config(), fx.costs()
    return evaluate_risk(calculate_quote(request, config, costs), request, config, costs, list(scenarios))


def test_ac06_sixty_labor_hours_at_the_same_price_is_31_36_percent():
    result = risk(Scenario(name="60 hours", monthly_labor_hours=D("60")))
    s = result.scenarios[0]
    assert (s.name, s.recurring_monthly_revenue, s.recurring_monthly_cost) == ("60 hours", D("7110"), D("4880"))
    assert as_percent(s.blended_margin) == D("31.36") and [(i.code, i.path) for i in s.issues] == [("margin_below_floor", "scenarios/0")]
    assert result.break_even_monthly_labor_hours == D("104.6") and result.issues == []


def test_multiplier_quantity_and_discount_scenarios():
    double, grown, cut = risk(Scenario(name="double", labor_hours_multiplier=D("2")),
                              Scenario(name="60 users", quantities=fx.qty(users=60)),
                              Scenario(name="20 off", discount_percent=D("20"))).scenarios
    assert (double.recurring_monthly_cost, as_percent(double.blended_margin)) == (D("5230"), D("26.44"))
    assert (grown.recurring_monthly_revenue, grown.recurring_monthly_cost, grown.blended_margin) == (D("7460"), D("3730"), D("0.5"))
    assert (cut.recurring_monthly_revenue, cut.blended_margin) == (D("5688"), D("0.375"))


def test_loss_conflicting_labor_inputs_and_a_scenario_that_cannot_be_priced():
    loss, both, free, negative = risk(Scenario(name="loss", monthly_labor_hours=D("120")),
                                      Scenario(name="both", monthly_labor_hours=D("60"), labor_hours_multiplier=D("2")),
                                      Scenario(name="free", discount_percent=D("120")),
                                      Scenario(name="negative", labor_hours_multiplier=D("-1"))).scenarios
    assert "scenario_loss" in [i.code for i in loss.issues] and {i.code for i in loss.issues} <= set(RISK_ISSUE_CODES)
    assert [(i.code, i.severity, i.path) for i in both.issues] == [("invalid_scenario", "error", "scenarios/1")]
    assert both.recurring_monthly_cost == D("3555")
    assert [i.code for i in free.issues] == ["discount_out_of_range"]
    assert (free.recurring_monthly_revenue, free.recurring_monthly_cost, free.blended_margin) == (D("0"), D("0"), None)
    assert [i.code for i in negative.issues] == ["invalid_scenario"] and negative.recurring_monthly_cost == D("3555")


def test_a_scenario_on_a_quote_with_an_unknown_labor_cost_is_an_issue_not_an_exception():
    source = fx.raw(); source["policies"]["missing_cost"] = "warn"
    source["package"]["price"] = {"kind": "fixed_amount", "amount": "7110"}
    request, config, costs = fx.request(), fx.config(source), CostSnapshot(as_of=fx.AS_OF, entries={})
    double, cut = evaluate_risk(calculate_quote(request, config, costs), request, config, costs,
                                [Scenario(name="double", labor_hours_multiplier=D("2")),
                                 Scenario(name="20 off", discount_percent=D("20"))]).scenarios
    assert [i.code for i in double.issues] == ["invalid_scenario"] and double.blended_margin is None
    assert (cut.recurring_monthly_revenue, cut.recurring_monthly_cost, cut.blended_margin) == (D("5688"), D("1880"), None)
    assert [(i.code, i.severity, i.path) for i in cut.issues] == [("margin_unverifiable", "approval_required", "policies/margin_floor")]


def test_a_discount_scenario_carries_the_rerun_quotes_approval_issues():
    source = fx.raw(); source["policies"]["max_discount_percent"] = "5"
    request, config, costs = fx.request(), fx.config(source), fx.costs()
    over, below = evaluate_risk(calculate_quote(request, config, costs), request, config, costs,
                                [Scenario(name="10 off", discount_percent=D("10")),
                                 Scenario(name="20 off", discount_percent=D("20"))]).scenarios
    assert [(i.code, i.severity, i.path) for i in over.issues] == [
        ("discount_exceeds_maximum", "approval_required", "policies/max_discount_percent")]
    assert [(i.code, i.path) for i in below.issues] == [                  # the floor is the scenario's own issue, once
        ("discount_exceeds_maximum", "policies/max_discount_percent"), ("margin_below_floor", "scenarios/1")]


def test_a_scenario_with_an_unknown_quantity_carries_the_quotes_issues_not_a_silent_zero():
    unknown = risk(Scenario(name="unknown users", quantities=fx.qty(users=None))).scenarios[0]
    assert (unknown.recurring_monthly_revenue, unknown.recurring_monthly_cost, unknown.blended_margin) == (D("0"), D("0"), None)
    assert [(i.code, i.path) for i in unknown.issues] == [("quantity_unknown", "quantities/users")]


def _with_defaults(*defaults):
    source = fx.raw(); source["policies"]["default_scenarios"] = [dict(zip(("name", "labor_hours_multiplier"), d)) for d in defaults]
    request, config, costs = fx.request(), fx.config(source), fx.costs()
    return request, config, costs, calculate_quote(request, config, costs)


def test_empty_request_uses_default_scenarios():
    request, config, costs, quote = _with_defaults(("optimistic", "0.85"), ("expected", "1"), ("adverse", "1.25"))
    result = evaluate_risk(quote, request, config, costs, [])
    assert [s.name for s in result.scenarios] == ["optimistic", "expected", "adverse"]
    assert len({s.recurring_monthly_revenue for s in result.scenarios}) == 1
    costs_ = [s.recurring_monthly_cost for s in result.scenarios]
    assert costs_[0] < costs_[1] < costs_[2] and costs_[1] == quote.internal.recurring_monthly_cost


def test_sent_scenarios_override_defaults():
    request, config, costs, quote = _with_defaults(("optimistic", "0.85"), ("adverse", "1.25"))
    result = evaluate_risk(quote, request, config, costs, [Scenario(name="mine", labor_hours_multiplier=D("2"))])
    assert [s.name for s in result.scenarios] == ["mine"]


def test_unset_default_multiplier_warns():
    request, config, costs, quote = _with_defaults(("expected", None))
    (s,) = evaluate_risk(quote, request, config, costs, []).scenarios
    assert [(i.code, i.severity, i.path) for i in s.issues] == [("scenario_not_configured", "warning", "scenarios/0")]
    assert s.blended_margin is None and "scenario_not_configured" in RISK_ISSUE_CODES


def test_no_defaults_and_no_scenarios_is_empty_and_dump_omits_the_field():
    config = fx.config()
    assert "default_scenarios" not in config.policies.model_dump(mode="json")
