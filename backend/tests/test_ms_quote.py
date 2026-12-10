import json
from datetime import date
from pathlib import Path
from decimal import Decimal as D
from uuid import uuid4

import pytest

from pydantic import ValidationError

from app.offer_templates.contracts import QuantityInput, QuoteRequest
from app.offer_templates.managed_services.quote import QUOTE_ISSUE_CODES, calculate_quote
from tests import managed_services_fixtures as fx

FULL = dict(quantities=fx.qty(users=50, endpoints=65, licenses=50, sites=1, phone_seats=10), selected_optional=["voip", "onboarding"])
REST = fx.qty(endpoints=65, licenses=50, sites=1)          # every count but users


def line(result, key):
    return next(l for l in result.lines if l.key == key)


def brief(result):
    return [(i.code, i.severity, i.path) for i in result.issues]


def test_ac06_price_is_7110_on_a_cost_of_3555():
    r = calculate_quote(fx.request(), fx.config(), fx.costs())
    assert (r.state, r.issues, r.currency, r.commercial_template, r.template_version) == ("calculated", [], "USD", "managed_services", "1.0.0")
    assert [(l.key, l.category, l.billing, l.quantity, l.amount, l.cost, l.included_in) for l in r.lines] == [
        ("package", "package", "recurring_monthly", D("1"), D("7110.00"), D("1675.00"), None),
        ("tooling", "management_protection", "recurring_monthly", D("65"), D("0"), D("780.00"), "package"),
        ("licenses", "productivity", "recurring_monthly", D("50"), D("0"), D("1100.00"), "package")]
    assert r.totals.recurring_monthly == D("7110") and r.internal.recurring_monthly_cost == D("3555")
    assert r.workload.monthly_hours == D("33.5")


def test_ac07_included_tool_cost_is_counted_once_and_not_charged():
    r = calculate_quote(fx.request(), fx.config(), fx.costs())
    tool = line(r, "tooling")
    assert (tool.amount, tool.unit_price, tool.included_in, tool.cost) == (D("0"), D("0"), "package", D("780"))
    assert sum(l.cost for l in r.lines) == r.internal.recurring_monthly_cost == D("3555")
    assert sorted(r.cost_snapshot.entries) == ["licenses", "role:l1", "tooling"]
    assert (r.cost_snapshot.entries["tooling"].source, r.cost_snapshot.entries["tooling"].unit_cost) == ("config", D("12"))


def test_a_component_included_in_another_adds_its_cost_to_that_line_and_is_shown_at_zero():
    source = fx.raw()
    source["components"][0]["price"] = {"kind": "included", "in_component": "licenses"}
    source["components"][1]["price"] = {"kind": "target_margin", "margin": "0.5"}
    r = calculate_quote(fx.request(), fx.config(source), fx.costs())
    tool, seat = line(r, "tooling"), line(r, "licenses")
    assert (tool.amount, tool.included_in, tool.cost) == (D("0"), "licenses", D("780"))
    assert (seat.amount, seat.cost, seat.included_in) == (D("3760.00"), D("1100"), None)       # (1100 + 780) / 0.5
    assert line(r, "package").amount == D("3350.00")                                           # labor only
    assert r.totals.recurring_monthly == D("7110") and r.internal.recurring_monthly_cost == D("3555")


def test_ac04_one_device_allowance_gives_15_extra_and_licenses_stay_independent():
    c = fx.config(fx.extended())
    r = calculate_quote(fx.request(), c, fx.costs())
    extra = line(r, "extra_endpoints")
    assert (extra.quantity, extra.unit_price, extra.amount) == (D("15"), D("20"), D("300.00"))
    assert line(r, "licenses").quantity == D("50") and line(r, "tooling").quantity == D("65")
    fewer = calculate_quote(fx.request(quantities=fx.qty(users=50, endpoints=40, licenses=50, sites=1)), c, fx.costs())
    assert line(fewer, "extra_endpoints").quantity == 0 and line(fewer, "extra_endpoints").amount == 0


def test_ac22_totals_equal_displayed_lines_and_optional_counts_only_when_selected():
    c = fx.config(fx.extended())
    base = calculate_quote(fx.request(), c, fx.costs())
    assert [l.key for l in base.lines] == ["package", "tooling", "licenses", "extra_endpoints"]
    assert (base.totals.recurring_monthly, base.totals.one_time, base.totals.contract_value) == (D("7410"), D("0"), None)
    r = calculate_quote(fx.request(term_months=24, **FULL), c, fx.costs())
    assert (line(r, "voip").amount, line(r, "voip").cost, line(r, "voip").optional) == (D("250"), D("350"), True)
    assert (line(r, "onboarding").billing, line(r, "onboarding").amount, line(r, "onboarding").cost) == ("one_time", D("1500"), D("300"))
    assert r.totals.recurring_monthly == sum(l.amount for l in r.lines if l.billing == "recurring_monthly") == D("7660")
    assert r.totals.one_time == sum(l.amount for l in r.lines if l.billing == "one_time") == D("1500")
    assert (r.totals.term_months, r.totals.contract_value, r.totals.first_year_value) == (24, D("185340"), D("93420"))
    assert (r.internal.recurring_monthly_cost, r.internal.one_time_cost) == (D("3905"), D("300"))


def test_ac22_assumptions_label_unconfirmed_counts_and_annual_billing():
    source = fx.raw(); source["terms"] = {"customer_billing": "annual_prepaid", "customer_term_months": 12}
    q = {**REST, "users": QuantityInput(value=D(50), source="estimated")}
    r = calculate_quote(fx.request(quantities=q, mode="indicative"), fx.config(source), fx.costs())    # firm refuses an estimate (2b)
    assert r.assumptions == ["Indicative estimate, not a firm quote.", "Supported users (50 user) is estimated, not confirmed.",
                             "Recurring charges are billed annually in advance; the monthly figure is an equivalent."]
    assert (r.totals.term_months, r.totals.contract_value) == (12, D("85320"))


def test_ac09_unknown_is_not_zero():
    c = fx.config(fx.extended())
    assert calculate_quote(fx.request(), c, fx.costs()).state == "calculated"     # telecom not selected: no phone count needed
    firm = calculate_quote(fx.request(selected_optional=["voip"]), c, fx.costs())
    assert firm.state == "needs_input" and "voip" not in [l.key for l in firm.lines]
    assert brief(firm) == [("quantity_unknown", "error", "quantities/phone_seats")]
    soft = calculate_quote(fx.request(selected_optional=["voip"], mode="indicative"), c, fx.costs())
    assert soft.state == "needs_input" and soft.issues[0].severity == "warning"
    assert soft.assumptions[:2] == ["Indicative estimate, not a firm quote.",
                                    "Phone seats is unknown; lines that depend on it are not priced."]
    known = fx.qty(users=50, endpoints=65, licenses=50, sites=1, phone_seats=0)
    zero = calculate_quote(fx.request(quantities=known, selected_optional=["voip"]), c, fx.costs())
    assert zero.state == "calculated" and line(zero, "voip").amount == 0


def test_a_confirmed_zero_for_a_required_driver_is_zero_and_minimums_still_apply():
    source = fx.raw()
    source["components"][1].update(price={"kind": "fixed_rate", "unit_price": "20", "minimum_units": "60"}, cost={"kind": "none"})
    source["package"] = {"price": {"kind": "unit_rates", "rates": [{"driver": "users", "unit_price": "100"}]},
                         "minimum_monthly_revenue": "2500"}
    r = calculate_quote(fx.request(quantities=fx.qty(users=0, endpoints=0, licenses=0, sites=0)), fx.config(source), fx.costs())
    assert (r.state, r.issues) == ("calculated", [])
    assert (line(r, "package").amount, line(r, "licenses").quantity, line(r, "licenses").amount) == (D("2500"), D("60"), D("1200"))
    assert (line(r, "tooling").quantity, line(r, "tooling").cost) == (D("0"), D("0"))
    assert r.totals.recurring_monthly == D("3700") and min(r.totals.recurring_monthly, r.totals.one_time, r.totals.first_year_value) >= 0


SAME = {"kind": "fixed", "unit_cost": "20"}
TIERS = [{"up_to": "25", "unit_price": "30"}, {"up_to": None, "unit_price": "20"}]


@pytest.mark.parametrize("price, cost, amount, line_cost", [                     # 50 licenses, priced on their own
    ({"kind": "target_margin", "margin": "0.5"}, SAME, "2000", "1000"),          # AC-05 on a line
    ({"kind": "markup", "markup": "0.5"}, SAME, "1500", "1000"),
    ({"kind": "pass_through"}, SAME, "1000", "1000"),
    ({"kind": "fixed_rate", "unit_price": "30"}, {"kind": "pooled", "monthly_cost": "1200", "denominator": "400"}, "1500", "150"),
    ({"kind": "fixed_rate", "unit_price": "20", "minimum_units": "60"}, {"kind": "none"}, "1200", "0"),
    ({"kind": "fixed_rate", "unit_price": None, "tiers": TIERS}, {"kind": "none"}, "1000", "0"),
    ({"kind": "fixed_rate", "unit_price": None, "tier_mode": "graduated", "tiers": TIERS}, {"kind": "none"}, "1250", "0"),
    ({"kind": "customer_provided"}, SAME, "0", "0"),
])
def test_price_policies_on_a_separately_priced_component(price, cost, amount, line_cost):
    source = fx.raw(); source["components"][1].update(price=price, cost=cost)
    priced = line(calculate_quote(fx.request(), fx.config(source), fx.costs()), "licenses")
    assert (priced.amount, priced.cost, priced.included_in) == (D(amount), D(line_cost), None)


@pytest.mark.parametrize("package, amount", [
    ({"price": {"kind": "markup", "markup": "1"}}, "7110"),
    ({"price": {"kind": "fixed_amount", "amount": "6000"}}, "6000"),
    ({"price": {"kind": "unit_rates", "rates": [{"driver": "users", "unit_price": "100"}, {"driver": "sites", "unit_price": "500"}]}}, "5500"),
    ({"price": {"kind": "fixed_amount", "amount": "6000"}, "minimum_monthly_revenue": "8000"}, "8000"),
])
def test_package_price_policies(package, amount):
    source = fx.raw(); source["package"] = package
    assert line(calculate_quote(fx.request(), fx.config(source), fx.costs()), "package").amount == D(amount)


def test_rounding_policy_whole_rounds_each_displayed_line_half_up():
    source = fx.raw(); source["package"]["price"]["margin"] = "0.3"                # 3555 / 0.7 = 5078.5714...
    cents = calculate_quote(fx.request(), fx.config(source), fx.costs())
    source["policies"]["rounding"] = "whole"
    whole = calculate_quote(fx.request(), fx.config(source), fx.costs())
    assert (str(line(cents, "package").amount), str(line(whole, "package").amount)) == ("5078.57", "5079")
    assert whole.totals.recurring_monthly == D("5079") and line(whole, "package").cost == D("1675.00")


def test_a_margin_price_on_a_zero_cost_base_needs_approval():
    source = fx.raw(); source["components"][1].update(price={"kind": "target_margin", "margin": "0.5"}, cost={"kind": "none"})
    r = calculate_quote(fx.request(), fx.config(source), fx.costs())
    assert (r.state, line(r, "licenses").amount) == ("needs_approval", D("0"))
    assert brief(r) == [("zero_cost_price", "approval_required", "components/1/price")]


@pytest.mark.parametrize("mutate, selected, code, path", [
    (lambda r: None, ["nope"], "unknown_component", "selected_optional"),
    (lambda r: r["components"][3].update(depends_on=["onboarding"]), ["voip"], "dependency_not_selected", "components/3"),
    (lambda r: r["components"][3].update(excludes=["onboarding"]), ["voip", "onboarding"], "excluded_together", "components/3"),
    (lambda r: r["package"]["price"].update(margin=None), [], "price_not_configured", "package/price/margin"),
])
def test_selection_errors_and_invalid_configuration_fail_closed(mutate, selected, code, path):
    source = fx.extended(); mutate(source)
    r = calculate_quote(fx.request(**{**FULL, "selected_optional": selected}), fx.config(source), fx.costs())
    assert r.state == "invalid" and brief(r) == [(code, "error", path)] and r.lines == [] and r.totals.recurring_monthly == 0


@pytest.mark.parametrize("over, code, path", [
    ({"term_months": 0}, "term_invalid", "term_months"),
    ({"term_months": -12}, "term_invalid", "term_months"),
    ({"term_months": 601}, "term_invalid", "term_months"),             # above MAX_TERM_MONTHS: refused before any rule sizes a list
    ({"term_months": 10**9}, "term_invalid", "term_months"),
    ({"as_of": date(2026, 11, 1)}, "as_of_mismatch", "as_of"),         # not the date the costs were resolved for
    ({"quantities": {**REST, "users": QuantityInput(value=D(-1), source="confirmed")}}, "negative_quantity", "quantities/users"),
    ({"quantities": {**REST, "users": QuantityInput(value=D(50), source="estimated", low=D(60), high=D(40))}},
     "quantity_range_invalid", "quantities/users"),
])
def test_a_boundary_request_value_is_an_issue_never_an_exception(over, code, path):
    r = calculate_quote(fx.request(**over), fx.config(), fx.costs())
    assert r.state == "invalid" and brief(r) == [(code, "error", path)] and code in QUOTE_ISSUE_CODES
    assert r.lines == [] and (r.totals.recurring_monthly, r.totals.one_time, r.totals.first_year_value) == (0, 0, 0)


def test_a_rule_refusal_and_a_missing_catalog_cost_are_issues_at_the_component():
    capped = fx.raw()                                                    # 50 licenses, the last tier ends at 25
    capped["components"][1].update(price={"kind": "fixed_rate", "unit_price": None, "tiers": TIERS[:1]}, cost={"kind": "none"})
    r = calculate_quote(fx.request(), fx.config(capped), fx.costs())
    assert r.state == "invalid" and brief(r) == [("quantity_above_last_tier", "error", "components/1")] and r.lines == []
    gone = fx.raw(); gone["components"][0]["cost"] = {"kind": "catalog", "catalog_item_id": str(uuid4())}   # item deleted
    r = calculate_quote(fx.request(), fx.config(gone), fx.costs())
    assert r.state == "invalid" and brief(r) == [("cost_missing", "error", "components/0/cost")] and r.lines == []


def test_a_package_whose_labor_depends_on_an_unknown_count_is_not_priced():
    r = calculate_quote(fx.request(quantities=REST), fx.config(), fx.costs())          # users unknown
    assert r.state == "needs_input" and brief(r) == [("quantity_unknown", "error", "quantities/users")]
    assert "package" not in [l.key for l in r.lines] and r.totals.recurring_monthly == 0 and "users" not in r.quantities
    loose = fx.raw(); loose["drivers"][0]["required"] = False
    r = calculate_quote(fx.request(quantities=REST), fx.config(loose), fx.costs())
    assert r.state == "needs_input" and "package" not in [l.key for l in r.lines]


def test_a_number_too_large_to_round_is_an_issue_never_an_exception():
    source = fx.raw(); source["activities"][0]["method"].update(tickets_per_unit="999999", minutes_per_ticket="999999")
    q = fx.qty(users="999999999999", endpoints=65, licenses=50, sites=1)
    r = calculate_quote(fx.request(quantities=q), fx.config(source), fx.costs(fx.role("l1", "999999999999.99")))
    assert r.state == "invalid" and brief(r) == [("number_out_of_range", "error", "activities/0")] and r.lines == []


def test_selection_issues_are_deduplicated_in_linear_time(monkeypatch):
    from app.offer_templates.contracts import Issue, ValidationResult
    from app.offer_templates.managed_services import quote as quote_module

    class Counted(str):
        hashed = 0

        def __hash__(self):
            Counted.hashed += 1
            return str.__hash__(self)

    prior = [Issue.model_construct(path=Counted(f"activities/{n}/role_key"), code="cost_missing", severity="warning",
                                   message="m", remediation="") for n in range(1000)]
    monkeypatch.setattr(quote_module, "validate_config", lambda config, costs: ValidationResult.model_construct(issues=prior))
    source = fx.raw()
    keys = [f"o{n}" for n in range(40)]
    source["components"] += [{"key": k, "name": k, "category": "custom", "requirement": "optional",
                              "quantity": {"kind": "fixed", "quantity": "1"}, "price": {"kind": "fixed_rate", "unit_price": "1"},
                              "excludes": keys[n + 1:]} for n, k in enumerate(keys)]
    r = calculate_quote(fx.request(selected_optional=keys), fx.config(source), fx.costs())
    assert [i.code for i in r.issues].count("excluded_together") == 40 * 39 // 2 and r.state == "invalid"
    assert Counted.hashed < 10_000                                        # rebuilding the seen set per issue is 780 x 1000


def test_a_workload_total_too_large_to_hold_is_an_issue_never_an_exception():
    from tests.test_ms_workload import _huge_tickets
    q = fx.qty(users="999999999999", endpoints=65, licenses=50, sites=1)
    r = calculate_quote(fx.request(quantities=q), fx.config(_huge_tickets(80)), fx.costs())
    assert r.state == "invalid" and r.lines == [] and {i.code for i in r.issues} == {"number_out_of_range"}
    assert {i.path for i in r.issues} == {f"activities/{n}" for n in range(80)}


def test_a_cost_roll_up_too_large_to_hold_is_an_issue_at_the_charging_line():
    source = fx.raw()
    source["drivers"].append({"key": "big", "label": "Big", "unit": "unit", "classification": "custom"})
    source["components"] += [{"key": f"x{n}", "name": "x", "category": "custom", "price": dict(fx.PKG),
                              "quantity": {"kind": "driver", "driver": "big", "multiplier": "90"},
                              "cost": {"kind": "fixed", "unit_cost": "999999999999"}} for n in range(300)]
    q = fx.qty(users=50, endpoints=65, licenses=50, sites=1, big="999999999999")   # each cost is below the line limit
    r = calculate_quote(fx.request(quantities=q), fx.config(source), fx.costs())
    assert r.state == "invalid" and r.lines == [] and brief(r) == [("number_out_of_range", "error", "package")]


def test_a_configuration_over_the_dependency_cap_closes_the_quote():
    source = fx.raw(); source["components"][0]["excludes"] = ["licenses"] * 5001
    r = calculate_quote(fx.request(), fx.config(source), fx.costs())
    assert r.state == "invalid" and brief(r) == [("too_many_dependencies", "error", "components")] and r.lines == []
    assert (r.totals.recurring_monthly, r.internal.recurring_monthly_cost) == (0, 0)


# Plan 2b task 1: extracted quantities, firm confirmation, uncovered drivers
PRE_2B = Path(__file__).parent / "fixtures" / "ms_pre_2b_quotes.json"


def test_pre_2b_config_quotes_unchanged():
    """The oracle was captured from engine ot-1 (HEAD 276287a) before any 2b change, not computed from the same code."""
    from tests.ms_pre_2b_capture import cases, compared
    expected = json.loads(PRE_2B.read_text())
    assert set(expected) == set(cases()) and len(expected) == 4
    for name, (config, request) in cases().items():
        assert compared(config, request) == expected[name], name
        result = calculate_quote(request, config, fx.costs())
        assert result.engine_version == "ot-3" and "choices" not in result.model_dump(mode="json")
    assert all(v["state"] == "calculated" and v["lines"] for v in expected.values())


@pytest.mark.parametrize("source", ["extracted", "estimated"])
def test_firm_refuses_an_unconfirmed_count_on_a_required_driver(source):
    q = {**REST, "users": QuantityInput(value=D(50), source=source)}
    r = calculate_quote(fx.request(quantities=q, mode="firm"), fx.config(), fx.costs())
    assert r.state == "invalid" and brief(r) == [("quantity_not_confirmed", "error", "quantities/users")]
    assert "quantity_not_confirmed" in QUOTE_ISSUE_CODES and "1.0" not in r.issues[0].message


def test_firm_accepts_a_derived_or_inventory_count_and_an_optional_driver_unconfirmed():
    for source in ("derived", "inventory", "confirmed"):
        q = {**REST, "users": QuantityInput(value=D(50), source=source)}
        assert calculate_quote(fx.request(quantities=q), fx.config(), fx.costs()).state == "calculated"
    src = fx.raw(); src["drivers"][0]["required"] = False
    q = {**REST, "users": QuantityInput(value=D(50), source="extracted")}
    assert calculate_quote(fx.request(quantities=q), fx.config(src), fx.costs()).state == "calculated"


def test_indicative_states_extracted():
    q = {**REST, "users": QuantityInput(value=D(50), source="extracted")}
    r = calculate_quote(fx.request(quantities=q, mode="indicative"), fx.config(), fx.costs())
    assert r.state == "calculated" and r.issues == []
    assert "Supported users (50 user) is extracted, not confirmed." in r.assumptions


def counted_config() -> dict:
    src = fx.raw()
    src["drivers"].append({"key": "printers", "label": "Printers", "unit": "printer", "classification": "custom", "covered": False})
    return src


def test_uncovered_driver_is_stated_in_assumptions_and_prices_nothing():
    base = calculate_quote(fx.request(), fx.config(), fx.costs())
    q = {**fx.qty(users=50, endpoints=65, licenses=50, sites=1), **fx.qty(printers=7)}
    r = calculate_quote(fx.request(quantities=q), fx.config(counted_config()), fx.costs())
    assert r.state == "calculated" and r.assumptions == ["Printers (7 printer) counted, not covered."]
    assert (r.lines, r.totals) == (base.lines, base.totals) and set(r.quantities) == {"users", "endpoints", "licenses", "sites", "printers"}
    assert calculate_quote(fx.request(), fx.config(counted_config()), fx.costs()).state == "calculated"   # no value: no statement


@pytest.mark.parametrize("value,code", [("-5", "negative_quantity")])
def test_a_counted_driver_value_is_validated_like_a_covered_one(value, code):
    q = {**fx.qty(users=50, endpoints=65, licenses=50, sites=1), **fx.qty(printers=value)}
    r = calculate_quote(fx.request(quantities=q), fx.config(counted_config()), fx.costs())
    assert brief(r) == [(code, "error", "quantities/printers")] and r.state == "invalid"
    assert not any("counted" in a for a in r.assumptions)


def test_a_counted_driver_with_an_inverted_range_is_refused():
    q = {**fx.qty(users=50, endpoints=65, licenses=50, sites=1),
         "printers": QuantityInput(low=D(9), value=D(7), high=D(8), source="confirmed")}
    r = calculate_quote(fx.request(quantities=q), fx.config(counted_config()), fx.costs())
    assert brief(r) == [("quantity_range_invalid", "error", "quantities/printers")]


def _with_factor(multiplier="1.25"):
    source = fx.raw()
    source["complexity_factors"] = [{"key": "legacy", "label": "Legacy", "multiplier": multiplier, "activities": ["reactive"]}]
    return fx.config(source)


def test_unknown_factor_refused():
    r = calculate_quote(fx.request(complexity=["nope"]), _with_factor(), fx.costs())
    assert [(i.code, i.path, i.severity) for i in r.issues if i.code == "unknown_complexity_factor"] == [("unknown_complexity_factor", "complexity/0", "error")]
    assert r.state == "invalid" and "unknown_complexity_factor" in QUOTE_ISSUE_CODES


def test_chosen_factor_without_multiplier():
    r = calculate_quote(fx.request(complexity=["legacy"]), _with_factor(None), fx.costs())
    assert [(i.code, i.path) for i in r.issues if i.code == "complexity_not_configured"] == [("complexity_not_configured", "complexity_factors/0/multiplier")]
    assert r.state == "invalid"
    assert calculate_quote(fx.request(), _with_factor(None), fx.costs()).state == "calculated"


def test_a_chosen_factor_raises_the_quote_and_discovery_lists_factors():
    from app.offer_templates.managed_services.discovery import discovery_schema
    c = _with_factor()
    base = calculate_quote(fx.request(), c, fx.costs())
    r = calculate_quote(fx.request(complexity=["legacy"]), c, fx.costs())
    assert r.state == "calculated" and r.totals != base.totals
    assert discovery_schema(c, [])["x-complexity-factors"] == [{"key": "legacy", "label": "Legacy"}]
    assert "x-complexity-factors" not in discovery_schema(fx.config(), [])


@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_chosen_factor_at_or_below_zero_is_not_configured(value):
    r = calculate_quote(fx.request(complexity=["legacy"]), _with_factor(value), fx.costs())
    assert r.state == "invalid" and [(i.code, i.path) for i in r.issues if i.code == "complexity_not_configured"] == [
        ("complexity_not_configured", "complexity_factors/0/multiplier")]


def test_a_cap_below_one_is_refused_by_the_quote():
    source = fx.raw()
    source["complexity_factors"] = [{"key": "legacy", "label": "L", "multiplier": "1.25", "activities": ["reactive"]}]
    source["policies"]["max_complexity_multiplier"] = "0.5"
    r = calculate_quote(fx.request(complexity=["legacy"]), fx.config(source), fx.costs())
    assert r.state == "invalid" and "complexity_cap_invalid" in {i.code for i in r.issues}


def test_a_request_choosing_too_many_factors_is_refused():
    from pydantic import ValidationError
    from app.offer_templates.contracts import MAX_COMPLEXITY_FACTORS
    assert fx.request(complexity=["a"] * MAX_COMPLEXITY_FACTORS)
    with pytest.raises(ValidationError):
        fx.request(complexity=["a"] * (MAX_COMPLEXITY_FACTORS + 1))


def test_coverage_adds_one_assumption_sentence():
    source = fx.raw(); source["terms"]["coverage"] = "business_hours_8x5"
    base = calculate_quote(fx.request(), fx.config(), fx.costs())
    r = calculate_quote(fx.request(), fx.config(source), fx.costs())
    assert r.assumptions == [*base.assumptions, "Coverage: business hours (8×5)."]
    assert (r.lines, r.totals) == (base.lines, base.totals)


# --- Plan 2b task 5: included-hours blocks with overage ---
def _block(hours="45", included="40", price="2500", rate="120", overage="estimate", quantity="1", **kept):
    source = fx.raw()
    source["components"].append({
        "key": "block", "name": "Support block", "category": "reactive", "unit": "block",
        "quantity": {"kind": "fixed", "quantity": quantity},
        "price": {"kind": "hours_block", "included_hours": included, "block_price": price, "overage_rate": rate,
                  "overage": overage, **kept}})
    source["activities"].append({"key": "block_work", "name": "Block work", "category": "reactive", "role_key": "l1",
                                 "method": {"kind": "fixed_hours", "hours": hours}, "covered_by": "block"})
    return source


def test_block_with_estimated_overage():
    r = calculate_quote(fx.request(), fx.config(_block()), fx.costs())
    assert r.state == "calculated" and r.issues == []
    block, over = line(r, "block"), line(r, "block:overage")
    assert (block.billing, block.amount, block.cost) == ("recurring_monthly", D("2500.00"), D("2250.00"))
    assert (over.billing, over.quantity, over.unit_price, over.amount, over.cost, over.category, over.name, over.unit, over.optional) == (
        "usage", D("5"), D("120.00"), D("600.00"), D("0"), "reactive", "Support block overage", "hour", False)
    assert r.totals.usage_estimate_monthly == D("600.00")
    assert r.lines.index(over) == r.lines.index(block) + 1
    assert r.internal.margin_by_category["reactive"] is not None


def test_block_rate_only():
    r = calculate_quote(fx.request(), fx.config(_block(overage="rate_only")), fx.costs())
    assert not any(l.key == "block:overage" for l in r.lines) and r.totals.usage_estimate_monthly == D("0")
    assert "Hours beyond 40 a month are billed at 120.00 an hour." in r.assumptions


def test_no_overage_line_when_the_hours_fit():
    r = calculate_quote(fx.request(), fx.config(_block(hours="30")), fx.costs())
    assert not any(l.key == "block:overage" for l in r.lines)


def test_monitoring_plus_billable_remediation():
    r = calculate_quote(fx.request(), fx.config(_block(included="0")), fx.costs())
    assert (line(r, "block:overage").quantity, line(r, "block:overage").amount) == (D("45"), D("5400.00"))


def test_block_quantity_scales_allowance():
    r = calculate_quote(fx.request(), fx.config(_block(quantity="2", hours="85")), fx.costs())
    assert (line(r, "block").amount, line(r, "block:overage").quantity) == (D("5000.00"), D("5"))


def test_the_discount_applies_to_the_block_not_the_overage():
    r = calculate_quote(fx.request(discount_percent=D("10")), fx.config(_block()), fx.costs())
    assert (line(r, "block").amount, line(r, "block:overage").amount) == (D("2250.00"), D("600.00"))


@pytest.mark.parametrize("field", ["included_hours", "block_price", "overage_rate"])
def test_unset_block_numbers_are_not_configured(field):
    source = _block(); source["components"][-1]["price"][field] = None
    r = calculate_quote(fx.request(), fx.config(source), fx.costs())
    assert r.state == "invalid" and ("price_not_configured", f"components/{len(source['components']) - 1}/price/{field}") in {(i.code, i.path) for i in r.issues}


def test_a_config_without_a_block_dumps_no_hours_block():
    assert "hours_block" not in json.dumps(fx.config().model_dump(mode="json"))


def test_the_overage_line_follows_the_whole_rounding_policy():
    source = _block(rate="120.40", overage="estimate"); source["policies"]["rounding"] = "whole"
    r = calculate_quote(fx.request(), fx.config(source), fx.costs())
    over = line(r, "block:overage")
    assert (over.unit_price, over.amount) == (D("120"), D("602"))
    assert not any("an hour" in a for a in r.assumptions)
    only = _block(rate="120.40", overage="rate_only"); only["policies"]["rounding"] = "whole"
    assert "Hours beyond 40 a month are billed at 120 an hour." in calculate_quote(fx.request(), fx.config(only), fx.costs()).assumptions


def test_estimate_mode_has_no_rate_sentence():
    assert not any("an hour" in a for a in calculate_quote(fx.request(), fx.config(_block()), fx.costs()).assumptions)


# --- Plan 2b task 6: onboarding treatment ---
def _onboarding(mode, amount="1500", **terms):
    source = fx.extended()
    onboarding = next(c for c in source["components"] if c["key"] == "onboarding")
    onboarding.update(onboarding=mode, price={"kind": "fixed_amount", "amount": amount})
    source["terms"].update(terms)
    return source


def _onboard_quote(mode, amount="1500", request_term=12, **terms):
    return calculate_quote(fx.request(selected_optional=["onboarding"], term_months=request_term, **{}),
                           fx.config(_onboarding(mode, amount, **terms)), fx.costs())


def _kit_source(mode="amortize"):
    source = _onboarding(mode)
    source["components"].append({"key": "kit", "name": "Onboarding kit", "category": "transition", "unit": "kit",
                                 "billing": "one_time", "requirement": "optional", "depends_on": ["onboarding"],
                                 "quantity": {"kind": "fixed", "quantity": "1"},
                                 "price": {"kind": "included", "in_component": "onboarding"},
                                 "cost": {"kind": "fixed", "unit_cost": "1200"}})
    return source


def test_an_included_line_in_an_amortized_onboarding_spreads_its_cost_too():
    kwargs = dict(selected_optional=["onboarding", "kit"], term_months=12)
    am = calculate_quote(fx.request(**kwargs), fx.config(_kit_source()), fx.costs())
    charged = calculate_quote(fx.request(**kwargs), fx.config(_kit_source("charge")), fx.costs())
    assert am.state == "calculated" and am.internal.one_time_cost == 0
    assert (line(am, "kit").cost, line(am, "kit").billing) == (D("100.00"), "recurring_monthly")
    assert am.internal.recurring_monthly_cost == charged.internal.recurring_monthly_cost + D("125.00")
    assert charged.internal.one_time_cost == D("1500.00")
    revenue = am.totals.recurring_monthly
    assert am.internal.blended_margin == (revenue - am.internal.recurring_monthly_cost) / revenue
    assert am.internal.margin_by_category["transition"] == D("0")   # 125 of revenue on (25 + 100) of monthly cost


def test_waive_keeps_cost_zero_charge():
    charged = _onboard_quote("charge")
    waived = calculate_quote(fx.request(selected_optional=["onboarding"], term_months=12, discount_percent=D("10")),
                             fx.config(_onboarding("waive")), fx.costs())
    assert (line(charged, "onboarding").amount, line(charged, "onboarding").cost) == (D("1500.00"), D("300.00"))
    onb = line(waived, "onboarding")
    assert (onb.amount, onb.unit_price, onb.cost, onb.billing, onb.margin) == (D("0"), D("0"), D("300.00"), "one_time", None)
    assert waived.totals.one_time == 0 and waived.internal.one_time_cost == D("300.00")
    assert waived.state == "calculated" and not any(i.code.startswith("onboarding") for i in waived.issues)


def test_amortize_over_term():
    from app.offer_templates.shared.adjustments import amortize
    charged, am = _onboard_quote("charge"), _onboard_quote("amortize")
    onb = line(am, "onboarding")
    assert (onb.billing, onb.amount, onb.cost) == ("recurring_monthly", D("125.00"), D("25.00"))
    assert am.totals.one_time == 0 and am.internal.one_time_cost == 0
    assert am.totals.recurring_monthly == charged.totals.recurring_monthly + D("125.00")
    assert am.totals.contract_value == charged.totals.recurring_monthly * 12 + sum(amortize(D("1500"), 12))
    assert am.totals.contract_value == charged.totals.contract_value
    assert am.internal.recurring_monthly_cost == charged.internal.recurring_monthly_cost + D("25.00")


def test_amortize_keeps_every_cent_when_the_installments_differ():
    from app.offer_templates.shared.adjustments import amortize
    base = _onboard_quote("charge", "1000")
    am = _onboard_quote("amortize", "1000")
    installments = amortize(D("1000"), 12)
    assert installments[0] == D("83.33") and installments[-1] == D("83.37")
    assert line(am, "onboarding").amount == D("83.33")
    assert am.totals.contract_value == base.totals.recurring_monthly * 12 + sum(installments) == base.totals.contract_value
    assert am.totals.first_year_value == base.totals.recurring_monthly * 12 + sum(installments[:12])


def test_amortize_uses_the_configured_term_and_the_whole_rounding_policy():
    source = _onboarding("amortize", "1000", customer_term_months=24)
    source["policies"]["rounding"] = "whole"
    r = calculate_quote(fx.request(selected_optional=["onboarding"]), fx.config(source), fx.costs())
    assert line(r, "onboarding").amount == D("41") and r.totals.term_months == 24
    from app.offer_templates.shared.adjustments import amortize
    from app.offer_templates.shared.rounding import RoundingPolicy
    inst = amortize(D("1000"), 24, RoundingPolicy(mode="whole"))
    assert r.totals.first_year_value == (r.totals.recurring_monthly - inst[0]) * 12 + sum(inst[:12])


def test_amortize_needs_term():
    r = calculate_quote(fx.request(selected_optional=["onboarding"]), fx.config(_onboarding("amortize")), fx.costs())
    assert r.state == "invalid" and r.lines == [] and "amortize_needs_term" in QUOTE_ISSUE_CODES
    assert brief(r) == [("amortize_needs_term", "error", "components/4/onboarding")]
    assert not any(ch.isdigit() for ch in r.issues[0].message)
    # an unselected optional onboarding does not need a term
    assert calculate_quote(fx.request(), fx.config(_onboarding("amortize")), fx.costs()).state == "calculated"
    # the term can come from the configuration instead of the request
    assert _onboard_quote("amortize", request_term=None, customer_term_months=12).state == "calculated"


def test_a_config_that_charges_onboarding_dumps_no_onboarding_field():
    assert '"onboarding"' not in json.dumps([c["onboarding"] for c in fx.config(fx.extended()).model_dump(mode="json")["components"]
                                             if "onboarding" in c])
    assert all("onboarding" not in c for c in fx.config(fx.extended()).model_dump(mode="json")["components"])


@pytest.mark.parametrize("mode,amount,billing", [("waive", D("0"), "one_time"), ("amortize", D("375.00"), "recurring_monthly")])
def test_a_fixed_rate_onboarding_line_adds_up(mode, amount, billing):
    source = _onboarding(mode)
    next(c for c in source["components"] if c["key"] == "onboarding").update(
        quantity={"kind": "fixed", "quantity": "3"}, price={"kind": "fixed_rate", "unit_price": "1500"})
    r = calculate_quote(fx.request(selected_optional=["onboarding"], term_months=12), fx.config(source), fx.costs())
    onb = line(r, "onboarding")
    assert onb.billing == billing and onb.amount == (amount if mode == "waive" else D("375.00"))
    assert onb.unit_price * onb.quantity == onb.amount


# --- Plan 2b task 7: percent-of-subtotal fee ---
def _fee_source(percent="5", base=("svc_a", "svc_b"), **fee):
    source = fx.raw()
    source["components"] += [
        {"key": "svc_a", "name": "Service A", "category": "reactive", "quantity": {"kind": "fixed", "quantity": "1"},
         "price": {"kind": "fixed_amount", "amount": "1000"}},
        {"key": "svc_b", "name": "Service B", "category": "reactive", "quantity": {"kind": "fixed", "quantity": "1"},
         "price": {"kind": "fixed_amount", "amount": "500"}},
        {"key": "fee", "name": "Administration fee", "category": "fees", "quantity": {"kind": "fixed", "quantity": "1"},
         "price": {"kind": "percent_of_subtotal", "percent": percent, "base": list(base)}, **fee}]
    return source


def test_fee_on_discounted_base():
    r = calculate_quote(fx.request(discount_percent=D("10")), fx.config(_fee_source()), fx.costs())
    assert r.state == "calculated" and r.issues == []
    assert (line(r, "svc_a").amount, line(r, "svc_b").amount) == (D("900.00"), D("450.00"))
    fee = line(r, "fee")
    assert (fee.amount, fee.unit_price, fee.quantity, fee.billing, fee.cost, fee.included_in) == (
        D("67.50"), D("67.50"), D("1"), "recurring_monthly", D("0"), None)   # 5% of 1350, not discounted again
    assert r.lines[-1].key == "fee"
    assert r.totals.recurring_monthly == sum(l.amount for l in r.lines if l.billing == "recurring_monthly")
    assert "percent_of_subtotal" in json.dumps(fx.config(_fee_source()).model_dump(mode="json"))


def test_fee_blocked_with_base():
    source = fx.extended()
    source["components"].append({"key": "fee", "name": "Fee", "category": "fees", "quantity": {"kind": "fixed", "quantity": "1"},
                                 "price": {"kind": "percent_of_subtotal", "percent": "5", "base": ["extra_endpoints", "voip"]}})
    request = fx.request(selected_optional=["voip"])   # phone_seats is not known: voip is blocked
    r = calculate_quote(request, fx.config(source), fx.costs())
    assert r.state == "needs_input"
    assert not any(l.key in ("voip", "fee") for l in r.lines) and any(l.key == "extra_endpoints" for l in r.lines)
    assert any(i.code == "quantity_unknown" for i in r.issues)
    default = fx.extended()   # an empty base is every other charging line, so the same block applies
    default["components"].append({"key": "fee", "name": "Fee", "category": "fees", "quantity": {"kind": "fixed", "quantity": "1"},
                                  "price": {"kind": "percent_of_subtotal", "percent": "5"}})
    r2 = calculate_quote(request, fx.config(default), fx.costs())
    assert r2.state == "needs_input" and not any(l.key == "fee" for l in r2.lines)
    ok = calculate_quote(fx.request(), fx.config(default), fx.costs())   # voip not selected: nothing blocks the fee
    assert ok.state == "calculated" and any(l.key == "fee" for l in ok.lines)


def test_fee_blocked_when_the_blocked_line_is_included_in_its_base():
    source = fx.extended()
    source["components"].append({"key": "fee", "name": "Fee", "category": "fees", "quantity": {"kind": "fixed", "quantity": "1"},
                                 "price": {"kind": "percent_of_subtotal", "percent": "5", "base": ["extra_endpoints"]}})
    for base in (["package"], []):
        source["components"][-1]["price"]["base"] = base
        r = calculate_quote(fx.request(quantities=fx.qty(users=50, endpoints=None, licenses=50, sites=1)), fx.config(source), fx.costs())
        assert r.state == "needs_input" and not any(l.key in ("extra_endpoints", "fee") for l in r.lines)   # endpoints unknown


def test_default_base_is_the_other_charging_lines_with_the_fees_billing_and_never_a_fee():
    source = _fee_source(base=())
    source["components"].append({"key": "fee2", "name": "Second fee", "category": "fees", "quantity": {"kind": "fixed", "quantity": "1"},
                                 "price": {"kind": "percent_of_subtotal", "percent": "10", "base": []}})
    r = calculate_quote(fx.request(), fx.config(source), fx.costs())
    package, a, b = line(r, "package").amount, line(r, "svc_a").amount, line(r, "svc_b").amount
    assert line(r, "fee").amount == line(r, "fee2").amount * D("0.5") == (package + a + b) * D("0.05")
    assert line(r, "tooling").amount == 0   # an included line adds nothing


def test_the_fee_follows_effective_billing_and_waived_and_unselected_lines():
    source = fx.extended()
    onboarding = next(c for c in source["components"] if c["key"] == "onboarding")
    onboarding["price"] = {"kind": "fixed_amount", "amount": "1500"}
    one_time_fee = {"key": "setup_fee", "name": "Setup fee", "category": "fees", "billing": "one_time",
                    "quantity": {"kind": "fixed", "quantity": "1"}, "price": {"kind": "percent_of_subtotal", "percent": "10"}}
    source["components"].append(one_time_fee)
    unselected = calculate_quote(fx.request(), fx.config(source), fx.costs())
    assert line(unselected, "setup_fee").amount == D("0")                        # onboarding not selected: no base line
    charged = calculate_quote(fx.request(selected_optional=["onboarding"], term_months=12), fx.config(source), fx.costs())
    assert line(charged, "setup_fee").amount == D("150.00")
    onboarding["onboarding"] = "waive"
    waived = calculate_quote(fx.request(selected_optional=["onboarding"], term_months=12), fx.config(source), fx.costs())
    assert line(waived, "setup_fee").amount == D("0")                            # a waived line counts 0
    onboarding["onboarding"] = "amortize"
    source["components"] = [c for c in source["components"] if c["key"] != "setup_fee"]
    source["components"].append({**one_time_fee, "billing": "recurring_monthly", "key": "monthly_fee"})
    am = calculate_quote(fx.request(selected_optional=["onboarding"], term_months=12), fx.config(source), fx.costs())
    plain = calculate_quote(fx.request(term_months=12), fx.config(source), fx.costs())
    assert line(am, "onboarding").billing == "recurring_monthly"
    assert line(am, "monthly_fee").amount - line(plain, "monthly_fee").amount == D("12.50")   # 10% of the 125.00 installment


def test_the_fee_follows_the_rounding_policy():
    source = _fee_source(percent="3.3333"); source["policies"]["rounding"] = "whole"
    assert line(calculate_quote(fx.request(), fx.config(source), fx.costs()), "fee").amount == D("50")
    cents = _fee_source(percent="3.3333")
    assert line(calculate_quote(fx.request(), fx.config(cents), fx.costs()), "fee").amount == D("50.00")


def test_an_unset_or_negative_fee_percent_is_refused_by_the_existing_codes():
    unset = calculate_quote(fx.request(), fx.config(_fee_source(percent=None)), fx.costs())
    assert unset.state == "invalid" and ("price_not_configured", "components/4/price/percent") in {(i.code, i.path) for i in unset.issues}
    negative = calculate_quote(fx.request(), fx.config(_fee_source(percent="-5")), fx.costs())
    assert negative.state == "invalid" and ("negative_amount", "components/4/price/percent") in {(i.code, i.path) for i in negative.issues}


def test_fee_issue_codes_are_listed():
    from app.offer_templates.managed_services.validation import CONFIG_ISSUE_CODES
    assert {"fee_base_invalid", "fee_quantity_invalid"} <= set(CONFIG_ISSUE_CODES)


# Plan 2b task 8: margin defaults by organization, category and catalog item
SEATS = {"key": "seats", "name": "Seats", "category": "seat_care", "unit": "seat", "quantity": {"kind": "fixed", "quantity": "10"},
         "price": {"kind": "target_margin", "margin": None}, "cost": {"kind": "catalog", "catalog_item_id": "00000000-0000-4000-8000-000000000001"}}


def seats_quote(defaults=None, *, margin=None, package_margin="0.5"):
    from app.offer_templates.contracts import CostEntry, MarginDefaults
    source = fx.raw()
    source["components"].append({**SEATS, "price": {"kind": "target_margin", "margin": margin}})
    source["package"]["price"]["margin"] = package_margin
    entry = CostEntry(allocation_key="seats", unit_cost=D("10"), currency="USD", source="catalog_item")
    snapshot = fx.costs(fx.role("l1", "50"), entry).model_copy(update={"margin_defaults": defaults or MarginDefaults()})
    return calculate_quote(fx.request(), fx.config(source), snapshot)


def test_margin_resolution_order():
    from app.offer_templates.contracts import MarginDefaults
    everything = MarginDefaults(default=D("0.5"), by_category={"seat_care": D("0.6")}, by_catalog_item={"seats": D("0.75")})
    item = seats_quote(everything)
    assert (line(item, "seats").amount, line(item, "seats").cost, line(item, "seats").margin_source) == (D("400.00"), D("100.00"), "catalog_item")
    assert line(item, "seats").margin == D("0.75") and item.state == "calculated" and item.issues == []
    category = seats_quote(MarginDefaults(default=D("0.5"), by_category={"seat_care": D("0.6")}))
    assert (line(category, "seats").amount, line(category, "seats").margin_source) == (D("250.00"), "category")
    organization = seats_quote(MarginDefaults(default=D("0.5"), by_category={"other": D("0.6")}))
    assert (line(organization, "seats").amount, line(organization, "seats").margin_source) == (D("200.00"), "organization")
    explicit = seats_quote(everything, margin="0.2")
    assert (line(explicit, "seats").amount, line(explicit, "seats").margin_source) == (D("125.00"), "offering")
    none = seats_quote()
    assert none.state == "invalid" and brief(none) == [("price_not_configured", "error", "components/2/price/margin")]
    assert none.lines == []


def test_a_package_margin_left_blank_uses_only_the_organization_default():
    from app.offer_templates.contracts import MarginDefaults
    plain = calculate_quote(fx.request(), fx.config(), fx.costs())
    defaults = MarginDefaults(default=D("0.5"), by_category={"package": D("0.9")}, by_catalog_item={"package": D("0.9")})
    package = line(seats_quote(defaults, margin="0.5", package_margin=None), "package")
    assert (package.amount, package.margin_source) == (line(plain, "package").amount, "organization")
    assert line(plain, "package").margin_source == "offering" and line(plain, "tooling").margin_source is None   # not a margin price
    only_category = seats_quote(MarginDefaults(by_category={"package": D("0.9")}, by_catalog_item={"seats": D("0.5")}), package_margin=None)
    assert only_category.state == "invalid" and brief(only_category) == [("price_not_configured", "error", "package/price/margin")]


def test_a_catalog_margin_applies_only_to_a_catalog_cost():
    from app.offer_templates.contracts import MarginDefaults
    source = fx.raw()
    source["components"].append({**SEATS, "key": "tools", "cost": {"kind": "fixed", "unit_cost": "10"}})
    defaults = MarginDefaults(default=D("0.5"), by_catalog_item={"tools": D("0.75")})
    r = calculate_quote(fx.request(), fx.config(source), fx.costs().model_copy(update={"margin_defaults": defaults}))
    assert (line(r, "tools").amount, line(r, "tools").margin_source) == (D("200.00"), "organization")


def test_margin_defaults_never_reach_the_public_view():
    from app.offer_templates.contracts import MarginDefaults, public_projection
    r = seats_quote(MarginDefaults(default=D("0.5"), by_category={"seat_care": D("0.6173")}, by_catalog_item={"seats": D("0.7319")}))
    public = json.dumps(public_projection(r))
    assert "margin_source" not in public and "margin_defaults" not in public and "0.6173" not in public and "0.7319" not in public
    assert "margin_source" in json.dumps(r.model_dump(mode="json")) and "margin_defaults" in json.dumps(r.model_dump(mode="json"))


def test_a_result_with_no_margin_default_hashes_as_before():
    r = calculate_quote(fx.request(), fx.config(), fx.costs())
    dumped = json.dumps(r.model_dump(mode="json"))
    assert "margin_source" in dumped and "margin_defaults" not in dumped   # the line's source is set; the empty defaults are omitted


def test_the_overage_hours_show_without_a_trailing_zero():
    r = calculate_quote(fx.request(), fx.config(_block(hours="40.5", included="33.5")), fx.costs())
    over = line(r, "block:overage")
    assert over.quantity == D("7") and str(over.quantity) == "7" and over.amount == D("840.00")


def test_a_hours_block_cannot_be_billed_as_usage():
    source = _block()
    next(c for c in source["components"] if c["key"] == "block")["billing"] = "usage"
    r = calculate_quote(fx.request(), fx.config(source), fx.costs())
    assert ("cadence_mismatch", "error", "components/2/price") in brief(r) and r.state == "invalid"


def test_amortized_and_waived_onboarding_are_explained_without_figures_of_cost():
    am = _onboard_quote("amortize", "1000")
    assert "Onboarding is billed in 12 monthly installments; the last is 83.37." in am.assumptions
    even = _onboard_quote("amortize", "1200")
    assert "Onboarding is billed in 12 monthly installments." in even.assumptions
    waived = _onboard_quote("waive")
    assert "Onboarding is waived." in waived.assumptions
    assert "waived" not in " ".join(_onboard_quote("charge").assumptions)


def test_ms_refuses_choices():
    r = calculate_quote(fx.request(choices={"tier": "poc", "kind": "audit"}), fx.config(), fx.costs())
    assert r.state == "invalid"
    assert brief(r) == [("unknown_choice", "error", "choices/kind"), ("unknown_choice", "error", "choices/tier")]
    assert "unknown_choice" in QUOTE_ISSUE_CODES and r.lines == []


def test_ms_hashes_unchanged_without_choices():
    from tests.ms_pre_2b_capture import cases, compared
    expected = json.loads(PRE_2B.read_text())
    for name, (config, request) in cases().items():
        assert compared(config, request) == expected[name], name  # lines, totals, issues and state
        assert "choices" not in calculate_quote(request, config, fx.costs()).model_dump()


def test_choices_key_pattern():
    with pytest.raises(ValidationError):
        QuoteRequest(choices={"Tier": "x"})
    with pytest.raises(ValidationError):
        QuoteRequest(choices={"tier": "Poc"})
    with pytest.raises(ValidationError):
        QuoteRequest(choices={f"k{i}": "x" for i in range(11)})
    assert QuoteRequest(choices={"tier": "poc"}).choices == {"tier": "poc"}
