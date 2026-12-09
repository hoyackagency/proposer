from decimal import Decimal as D
from uuid import uuid4

import pytest

from app.offer_templates.contracts import CostEntry, CostSnapshot
from app.offer_templates.managed_services import validation
from app.offer_templates.managed_services.validation import (
    CONFIG_ISSUE_CODES,
    NOT_CONFIGURED_CODES,
    charging_key,
    exposure_of,
    graph_inputs,
    validate_config,
)
from app.offer_templates.shared.commitments import SupplierTerms
from tests import managed_services_fixtures as fx

EMPTY = CostSnapshot(as_of=fx.AS_OF, entries={})
OWN_PRICE = {"kind": "fixed_rate", "unit_price": "30"}


def run(source, costs=None):
    return validate_config(fx.config(source), costs or fx.costs())


def codes(result, severity):
    return sorted({i.code for i in result.issues if i.severity == severity})


def tiers(*rows):
    return {"kind": "fixed_rate", "unit_price": None, "tiers": [{"up_to": up_to, "unit_price": price} for up_to, price in rows]}


def test_fixtures_have_no_issue():
    assert run(fx.raw()).issues == [] and run(fx.extended()).issues == [] and run(fx.raw()).ok


def test_null_numbers_and_absent_costs_are_not_configured_errors():
    source = fx.raw()
    source["components"][0]["cost"]["unit_cost"] = None
    source["activities"][0]["method"]["minutes_per_ticket"] = None
    source["package"]["price"]["margin"] = None
    result = run(source, EMPTY)
    assert codes(result, "error") == ["cost_missing", "cost_not_configured", "labor_not_configured", "price_not_configured"]
    assert {i.path for i in result.issues} == {"components/0/cost/unit_cost", "activities/0/method/minutes_per_ticket",
                                               "package/price/margin", "activities/0/role_key"}
    assert set(codes(result, "error")) <= set(NOT_CONFIGURED_CODES) <= set(CONFIG_ISSUE_CODES)


@pytest.mark.parametrize("mutate, code", [   # AC-17
    (lambda r: r["package"]["price"].update(margin="1"), "margin_out_of_range"),
    (lambda r: r["policies"].update(margin_floor="-0.1"), "margin_out_of_range"),
    (lambda r: r["components"][1].update(price={"kind": "markup", "markup": "-0.1"}), "markup_negative"),
    (lambda r: r["components"][0]["quantity"].update(multiplier="-1"), "negative_quantity"),
    (lambda r: r["components"][0]["cost"].update(unit_cost="-12"), "negative_amount"),
    (lambda r: r["components"][1].update(allocation_key="tooling"), "duplicate_allocation_key"),
    (lambda r: (r["components"][0].update(depends_on=["licenses"]), r["components"][1].update(depends_on=["tooling"])), "dependency_cycle"),
    (lambda r: (r["components"][0]["price"].update(in_component="licenses"),         # included in what depends on it
                r["components"][1].update(depends_on=["tooling"], price=OWN_PRICE)), "dependency_cycle"),
    (lambda r: r["components"][0].update(excludes=["licenses"]), "excluded_together"),
    (lambda r: r["components"][0].update(depends_on=["licenses"], excludes=["licenses"]), "excludes_dependency"),
    (lambda r: r["components"][0].update(billing="one_time"), "cadence_mismatch"),
    (lambda r: r["terms"].update(service_window="24/7 service desk"), "coverage_not_staffed"),
    (lambda r: r.update(package=None), "price_not_configured"),
    (lambda r: r["terms"].update(customer_term_months=0), "term_invalid"),
    (lambda r: r["policies"].update(max_discount_percent="120"), "discount_out_of_range"),
    (lambda r: r["components"][1].update(price=tiers(("50", "20"), ("25", "30"))), "tiers_invalid"),
    (lambda r: r["components"][1].update(price=tiers(("25", None), (None, "20"))), "tier_price_missing"),
    # record RB-2
    (lambda r: r["components"][1].update(supplier={"minimum_quantity": "-1"}), "negative_quantity"),
    (lambda r: r["policies"].update(stale_cost_days=-1), "negative_quantity"),
    # carry-over: a term is sized before any rule uses it
    (lambda r: r["terms"].update(customer_term_months=10**9), "term_invalid"),
    (lambda r: r["terms"].update(customer_term_months=-12), "term_invalid"),
    (lambda r: r["components"][1].update(supplier={"term_months": 10**9, "billing": "annual_prepaid"}), "term_invalid"),
])
def test_ac17_invalid_configuration_is_an_error(mutate, code):
    source = fx.raw(); mutate(source)
    result = run(source)
    assert code in codes(result, "error") and code in CONFIG_ISSUE_CODES and not result.ok


def test_a_negative_supplier_term_is_term_invalid():
    config = fx.config()
    config.components[1].supplier = SupplierTerms.model_construct(term_months=-1, billing="monthly", minimum_quantity=None, reducible=True)
    issue = next(i for i in validate_config(config, fx.costs()).issues if i.code == "term_invalid")
    assert issue.path == "components/1/supplier/term_months"


def test_an_absurd_term_never_reaches_the_commitment_probe(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the probe ran with an unvalidated term")
    monkeypatch.setattr(validation, "commitment_exposure", refuse)
    source = fx.raw(); source["terms"] = {"customer_term_months": 10**30}
    source["components"][1]["supplier"] = {"term_months": 10**30, "billing": "annual_prepaid"}
    result = run(source)
    assert {(i.code, i.path) for i in result.issues} == {("term_invalid", "terms/customer_term_months"),
                                                         ("term_invalid", "components/1/supplier/term_months")}


def test_the_component_count_is_capped_before_the_graph_runs():
    source = fx.raw()
    source["components"] = [{**source["components"][0], "key": f"c{n}", "excludes": [f"c{(n + 1) % 600}"]} for n in range(600)]
    result = run(source)
    assert [(i.code, i.severity, i.path) for i in result.issues] == [("too_many_components", "error", "components")]
    assert not result.ok and "too_many_components" in CONFIG_ISSUE_CODES
    source["components"] = [{**c, "excludes": []} for c in source["components"][:validation.MAX_COMPONENTS]]
    assert "too_many_components" not in {i.code for i in run(source).issues}


def test_cycle_issue_names_the_cycle():
    source = fx.raw()
    source["components"][0]["depends_on"] = ["licenses"]; source["components"][1]["depends_on"] = ["tooling"]
    issue = next(i for i in run(source).issues if i.code == "dependency_cycle")
    assert "tooling -> licenses -> tooling" in issue.message and issue.path == "components/0/depends_on"


def test_a_required_component_cannot_depend_on_an_optional_one():
    source = fx.extended(); source["components"][0]["depends_on"] = ["voip"]
    assert [(i.code, i.severity, i.path) for i in run(source).issues] == [("dependency_not_selected", "error", "components/0")]


def test_mixed_currency_stale_and_missing_cost_follow_policy():
    euro = fx.role("l1", "50").model_copy(update={"currency": "EUR"})
    stale = fx.role("l1", "50").model_copy(update={"stale": True})
    mixed = next(i for i in run(fx.raw(), fx.costs(euro)).issues if i.code == "mixed_currency")
    assert (mixed.severity, mixed.path) == ("error", "activities/0/role_key")
    assert "cost_stale" in codes(run(fx.raw(), fx.costs(stale)), "error")
    warn = fx.raw(); warn["policies"]["missing_cost"] = "warn"
    assert "cost_stale" in codes(run(warn, fx.costs(stale)), "warning")
    assert "cost_missing" in codes(run(warn, EMPTY), "error")           # the role feeds a target-margin price
    warn["package"]["price"] = {"kind": "fixed_amount", "amount": "7110"}
    assert "cost_missing" in codes(run(warn, EMPTY), "warning")


def test_a_catalog_cost_that_no_longer_resolves_is_reported_at_the_component():     # the catalog item was deleted
    source = fx.raw(); source["components"][0]["cost"] = {"kind": "catalog", "catalog_item_id": str(uuid4())}
    assert [(i.code, i.severity, i.path) for i in run(source).issues] == [("cost_missing", "error", "components/0/cost")]
    null = CostEntry(allocation_key="tooling", unit_cost=None, currency="USD", source="catalog_item")
    assert [(i.code, i.path) for i in run(source, fx.costs(fx.role("l1", "50"), null)).issues] == [("cost_missing", "components/0/cost")]


def test_a_missing_cost_behind_a_pass_through_price_is_an_error_even_under_warn():
    source = fx.raw(); source["policies"]["missing_cost"] = "warn"
    source["components"][1].update(price={"kind": "pass_through"}, cost={"kind": "catalog", "catalog_item_id": str(uuid4())})
    assert [(i.code, i.severity, i.path) for i in run(source).issues] == [("cost_missing", "error", "components/1/cost")]


def test_ac08_uncovered_supplier_commitment_follows_policy():
    source = fx.raw()
    source["components"][1]["supplier"] = {"term_months": 12, "billing": "annual_billed_monthly", "reducible": False}
    issue = next(i for i in run(source).issues if i.code == "uncovered_commitment")
    assert (issue.severity, issue.path) == ("warning", "components/1/supplier")
    source["policies"]["commitment_exposure"] = "block"
    assert "uncovered_commitment" in codes(run(source), "error")
    source["terms"] = {"customer_term_months": 12, "customer_can_reduce_quantities": False}
    assert run(source).issues == []
    source["components"][1]["supplier"] = {"billing": "annual_billed_monthly", "minimum_quantity": "10"}
    assert run(source).issues == []                                       # a minimum the customer's term covers
    source["terms"] = {}
    assert "uncovered_commitment" in codes(run(source), "error")          # the same minimum, month to month
    prepaid = fx.raw(); prepaid["components"][1]["supplier"] = {"billing": "annual_prepaid"}      # no term_months
    assert "uncovered_commitment" in codes(run(prepaid), "warning")
    prepaid["terms"] = {"customer_billing": "annual_prepaid"}
    assert run(prepaid).issues == []


def test_issue_texts_carry_no_figure_from_the_configuration():
    source = fx.raw()
    source["components"][0]["cost"]["unit_cost"] = "-4321"
    source["package"]["price"]["margin"] = "7.77"
    source["policies"]["margin_floor"] = "-0.987"
    for issue in run(source).issues:
        assert not any(figure in issue.message + issue.remediation for figure in ("4321", "7.77", "0.987"))


def test_shared_helpers_for_the_calculator():
    config = fx.config(fx.extended())
    nodes, depends_on, excludes, required = graph_inputs(config)
    assert nodes == [c.key for c in config.components] and required == {"tooling", "licenses", "extra_endpoints"}
    assert depends_on["tooling"] == [] and excludes["voip"] == []
    source = fx.raw()
    source["components"][1].update(price={"kind": "included", "in_component": "tooling"})
    source["components"][0].update(price=OWN_PRICE)
    chained = fx.config(source)
    assert graph_inputs(chained).depends_on["licenses"] == ["tooling"]
    assert (charging_key(chained, "licenses"), charging_key(chained, "tooling"), charging_key(config, "tooling")) == ("tooling", "tooling", "package")
    source["components"][0].update(price={"kind": "included", "in_component": "licenses"})
    assert charging_key(fx.config(source), "tooling") in ("tooling", "licenses")      # a cycle terminates
    supplier_source = fx.raw()
    supplier_source["components"][1]["supplier"] = {"term_months": 12, "billing": "annual_billed_monthly", "reducible": False}
    c = fx.config(supplier_source)
    assert exposure_of(c.components[0], c.terms, unit_cost=D(1), quantity=D(5)) == 0
    assert exposure_of(c.components[1], c.terms, unit_cost=D(2), quantity=D(5)) == D(2) * 5 * 12


def _timed(source):
    import time
    start = time.perf_counter()
    result = run(source)
    return result, time.perf_counter() - start


def test_a_huge_exclusion_list_is_refused_before_the_graph_runs():
    for entries in (["licenses"] * 6000, ["licenses"] * 100_000):
        source = fx.raw()
        source["components"][0]["excludes"] = entries
        result, seconds = _timed(source)
        assert [(i.code, i.severity, i.path) for i in result.issues] == [("too_many_dependencies", "error", "components")]
        assert not result.ok and "too_many_dependencies" in CONFIG_ISSUE_CODES and seconds < 2


def test_a_long_depends_on_list_and_the_edge_total_are_refused():
    source = fx.raw()
    source["components"][1]["depends_on"] = ["tooling"] * (validation.MAX_COMPONENTS + 1)
    assert [i.code for i in run(source).issues] == ["too_many_dependencies"]
    source = fx.raw()
    source["components"] = [{**source["components"][0], "key": f"c{n}", "depends_on": [], "excludes": [f"c{(n + 1) % 14}"] * 400} for n in range(14)]
    assert sum(len(c["excludes"]) for c in source["components"]) > validation.MAX_DEPENDENCY_EDGES
    assert [i.code for i in run(source).issues] == ["too_many_dependencies"]


def test_repeated_entries_are_collapsed_before_the_graph_is_built():
    source = fx.raw()
    source["components"][1]["depends_on"] = ["tooling", "tooling", "tooling"]
    source["components"][0]["excludes"] = ["licenses"] * 50
    inputs = graph_inputs(fx.config(source))
    assert inputs.depends_on["licenses"] == ["tooling"] and inputs.excludes["tooling"] == ["licenses"]
    assert "too_many_dependencies" not in {i.code for i in run(source).issues}


def test_the_activity_count_is_capped():
    source = fx.raw()
    activity = source["activities"][1]                                     # scheduled: no driver
    source["activities"] = [{**activity, "key": f"a{n}", "role_key": f"r{n}"} for n in range(validation.MAX_ACTIVITIES + 1)]
    result = run(source)
    assert [(i.code, i.severity, i.path) for i in result.issues] == [("too_many_activities", "error", "activities")]
    assert not result.ok and "too_many_activities" in CONFIG_ISSUE_CODES
    source["activities"] = source["activities"][:validation.MAX_ACTIVITIES]
    assert "too_many_activities" not in {i.code for i in run(source).issues}


def test_cap_below_one_is_issue():
    source = fx.raw(); source["policies"]["max_complexity_multiplier"] = "0.9"
    result = run(source)
    assert [(i.code, i.path) for i in result.issues if i.code == "complexity_cap_invalid"] == [("complexity_cap_invalid", "policies/max_complexity_multiplier")]
    assert "complexity_cap_invalid" in CONFIG_ISSUE_CODES and not result.ok
    source["policies"]["max_complexity_multiplier"] = "1"
    assert run(source).ok


@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_factor_multiplier_at_or_below_zero_is_an_issue(value):
    source = fx.raw()
    source["complexity_factors"] = [{"key": "f", "label": "F", "multiplier": value, "activities": ["reactive"]}]
    result = run(source)
    assert [(i.code, i.path) for i in result.issues] == [("negative_amount", "complexity_factors/0/multiplier")]


def test_an_unset_factor_multiplier_keeps_a_blank_config_valid():
    source = fx.raw()
    source["complexity_factors"] = [{"key": "f", "label": "F", "activities": ["reactive"]}]
    assert run(source).ok   # a blank starting point stays valid


def test_complexity_factor_counts_are_capped():
    from app.offer_templates.contracts import MAX_COMPLEXITY_FACTORS
    source = fx.raw()
    factor = {"key": "f", "label": "F", "multiplier": "1.1", "activities": ["reactive"]}
    source["complexity_factors"] = [{**factor, "key": f"f{n}"} for n in range(MAX_COMPLEXITY_FACTORS + 1)]
    result = run(source)
    assert [(i.code, i.path) for i in result.issues] == [("too_many_complexity_factors", "complexity_factors")]
    assert "too_many_complexity_factors" in CONFIG_ISSUE_CODES
    source["complexity_factors"] = source["complexity_factors"][:MAX_COMPLEXITY_FACTORS]
    assert run(source).ok
    source["complexity_factors"] = [{**factor, "activities": ["reactive"] * (validation.MAX_ACTIVITIES + 1)}]
    assert [i.code for i in run(source).issues] == ["too_many_complexity_factors"]


def _terms(**terms):
    source = fx.raw(); source["terms"].update(terms)
    return source


def test_structured_24x7_needs_on_call():
    source = _terms(coverage="always_24x7")
    assert [(i.code, i.path) for i in run(source).issues] == [("coverage_not_staffed", "terms/coverage")]
    source["activities"][0]["category"] = "on_call"
    assert run(source).ok
    # the free-text check is unchanged
    assert [(i.code, i.path) for i in run(_terms(service_window="24/7 desk")).issues] == [("coverage_not_staffed", "terms/service_window")]


def test_text_contradicts_coverage():
    result = run(_terms(coverage="business_hours_8x5", service_window="24/7 support"))
    assert "coverage_conflict" in codes(result, "error")
    assert run(_terms(coverage="business_hours_8x5", service_window="8x5 support")).ok


def test_restoration_before_response_warns():
    prio = [{"key": "p1", "label": "P1", "response_minutes": 60, "restoration_minutes": 30}]
    result = run(_terms(priorities=prio))
    assert codes(result, "warning") == ["priority_targets_inverted"] and result.ok
    prio[0]["restoration_minutes"] = 240
    assert not run(_terms(priorities=prio)).issues


def test_annual_percent_needs_percent_and_fixed_fee_needs_fee():
    assert codes(run(_terms(price_adjustment="annual_percent")), "error") == ["price_adjustment_incomplete"]
    assert run(_terms(price_adjustment="annual_percent", price_adjustment_percent="3")).ok
    assert codes(run(_terms(early_termination="fixed_fee")), "error") == ["early_termination_incomplete"]
    assert run(_terms(early_termination="fixed_fee", early_termination_fee="500")).ok
    assert run(_terms(price_adjustment="index_linked", early_termination="remaining_term_fees")).ok


def test_eligibility_range_and_list_cap():
    source = fx.raw(); source["eligibility"] = {"size_driver": "users", "min_size": 50, "max_size": 10}
    result = run(source)
    assert [(i.code, i.path) for i in result.issues] == [("eligibility_range_invalid", "eligibility/min_size")]
    source["eligibility"]["max_size"] = 50
    assert run(source).ok
    source["eligibility"]["technologies"] = ["t"] * (validation.MAX_TERMS_ENTRIES + 1)
    assert [i.code for i in run(source).issues] == ["too_many_terms_entries"]


@pytest.mark.parametrize("field", ["included_hours", "block_price", "overage_rate"])
def test_validate_reports_each_unset_hours_block_number(field):
    from tests.test_ms_quote import _block
    source = _block(); source["components"][-1]["price"][field] = None
    issues = validate_config(fx.config(source), fx.costs()).issues
    assert ("price_not_configured", f"components/{len(source['components']) - 1}/price/{field}") in {(i.code, i.path) for i in issues}


@pytest.mark.parametrize("billing", ["recurring_monthly", "usage"])
@pytest.mark.parametrize("mode", ["waive", "amortize"])
def test_onboarding_treatment_needs_a_one_time_component(billing, mode):
    source = fx.raw(); source["components"][1].update(billing=billing, onboarding=mode, price={"kind": "fixed_rate", "unit_price": "30"})
    result = run(source)
    assert [(i.code, i.severity, i.path) for i in result.issues if i.code == "onboarding_not_one_time"] == [
        ("onboarding_not_one_time", "error", "components/1/onboarding")]
    assert "onboarding_not_one_time" in CONFIG_ISSUE_CODES and not result.ok


def test_charge_and_one_time_waive_are_valid():
    source = fx.extended()
    assert run(source).ok
    source["components"][-1]["onboarding"] = "amortize"
    assert run(source).ok


# --- Plan 2b task 7: percent-of-subtotal fee ---
def _fee(base=("svc_a",), **over):
    from tests.test_ms_quote import _fee_source
    source = _fee_source(base=base)
    source["components"][-1].update(over)
    return source


def _at(result, code):
    return [(i.severity, i.path) for i in result.issues if i.code == code]


def test_a_well_formed_fee_is_valid_and_blank_percent_is_not_configured():
    assert run(_fee(base=("svc_a", "svc_b", "package"))).ok and run(_fee(base=())).ok
    source = _fee(); source["components"][-1]["price"]["percent"] = None
    assert [(i.code, i.path) for i in run(source).issues] == [("price_not_configured", "components/4/price/percent")]
    source["components"][-1]["price"]["percent"] = "-1"
    assert [(i.code, i.path) for i in run(source).issues] == [("negative_amount", "components/4/price/percent")]


@pytest.mark.parametrize("base", [("fee",), ("nope",), ("svc_a", "nope")])
def test_a_base_naming_a_fee_or_an_unknown_key_is_fee_base_invalid(base):
    result = run(_fee(base=base))
    assert [(i.code, i.severity) for i in result.issues] == [("fee_base_invalid", "error")] and not result.ok
    assert result.issues[0].path.startswith("components/4/price/base/")


def test_another_fee_in_the_base_and_another_billing_are_fee_base_invalid():
    from tests.test_ms_quote import _fee_source
    source = _fee_source(base=("svc_a", "second"))
    source["components"].append({**source["components"][-1], "key": "second", "price": {"kind": "percent_of_subtotal", "percent": "5", "base": ["svc_a"]}})
    assert _at(run(source), "fee_base_invalid") == [("error", "components/4/price/base/1")]
    other = _fee(base=("svc_a",)); other["components"][2]["billing"] = "one_time"
    assert _at(run(other), "fee_base_invalid") == [("error", "components/4/price/base/0")]


def test_effective_billing_decides_the_base_so_an_amortized_one_time_line_is_recurring():
    source = _fee(base=("svc_a",)); source["components"][2].update(billing="one_time", onboarding="amortize")
    assert not _at(run(source), "fee_base_invalid")
    source["components"][4]["billing"] = "one_time"   # the fee itself one time: the amortized line no longer matches it
    assert _at(run(source), "fee_base_invalid") == [("error", "components/4/price/base/0")]


@pytest.mark.parametrize("quantity", [{"kind": "fixed", "quantity": "2"}, {"kind": "fixed", "quantity": "0"},
                                      {"kind": "driver", "driver": "users"}])
def test_a_fee_quantity_other_than_fixed_one_is_fee_quantity_invalid(quantity):
    result = run(_fee(quantity=quantity))
    assert _at(result, "fee_quantity_invalid") == [("error", "components/4/quantity")] and not result.ok


def test_a_usage_fee_and_a_fee_with_onboarding_treatment_are_fee_base_invalid():
    assert _at(run(_fee(billing="usage", base=())), "fee_base_invalid") == [("error", "components/4/billing")]
    waived = _fee(billing="one_time", onboarding="waive", base=())
    assert _at(run(waived), "fee_base_invalid") == [("error", "components/4/onboarding")]
    amortized = _fee(billing="one_time", onboarding="amortize", base=())
    assert _at(run(amortized), "fee_base_invalid") == [("error", "components/4/onboarding")]


def test_a_margin_the_defaults_supply_is_not_a_missing_margin():
    from app.offer_templates.contracts import MarginDefaults
    from tests.test_ms_quote import SEATS
    source = fx.raw()
    source["components"].append(SEATS)
    source["package"]["price"]["margin"] = None
    snapshot = fx.costs(fx.role("l1", "50"), CostEntry(allocation_key="seats", unit_cost=D("10"), currency="USD", source="catalog_item"))
    missing = run(source, snapshot)
    assert {(i.code, i.path) for i in missing.issues} == {("price_not_configured", "package/price/margin"), ("price_not_configured", "components/2/price/margin")}
    with_default = snapshot.model_copy(update={"margin_defaults": MarginDefaults(default=D("0.4"))})
    assert run(source, with_default).issues == []
    only_item = snapshot.model_copy(update={"margin_defaults": MarginDefaults(by_catalog_item={"seats": D("0.4")}, by_category={"package": D("0.4")})})
    assert {(i.code, i.path) for i in run(source, only_item).issues} == {("price_not_configured", "package/price/margin")}
    odd = snapshot.model_copy(update={"margin_defaults": MarginDefaults(default=D("1"))})   # a default that cannot be a margin is refused
    assert {i.code for i in run(source, odd).issues} == {"margin_out_of_range"}
    assert {i.message for i in run(source, odd).issues} == {"The package margin must be zero or more and below one.", "The margin must be zero or more and below one."}
