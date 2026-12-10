from decimal import Decimal as D

import pytest

from app.offer_templates.contracts import QuantityInput, QuoteRequest, public_projection
from app.offer_templates.software_development.config import SoftwareDevelopmentConfig
from app.offer_templates.software_development.planning import price_planning
from app.offer_templates.software_development.quote import ISSUE_CODES, calculate_quote
from app.schemas.planning import PlanningScopeInputs
from app.services.pricing import planning as legacy
from app.services.pricing.planning import price_planning_scope
from tests.sd_fixtures import costs, hoyack_config, raw_config, role_cost
from tests.test_sd_planning_parity import MATRIX, SCOPES, catalog_with, decimal_scope

ASSESSMENT_SENTENCE = "Remediation and adoption are conditional on confirmed repository access and are not priced."
PREFIXES = ("planning", "block:", "overage:", "tm:")


def q(value, source="confirmed"):
    return QuantityInput(value=D(str(value)), source=source)


def unknown():
    return QuantityInput(value=None, source="unknown")


GREEN = {"functional_areas": q(12), "ux_views": q(14), "external_integrations": q(4), "research_items": q(2),
         "has_ux": q(1), "prototype": q(1), "client_hard_specs": q(0), "compliance_or_nfr": q(1)}
BROWN = {"functional_areas": q(3), "repos_or_locations": q(4), "approx_loc_k": q(200), "repository_access": q(1),
         "expected_monthly_hours": q(60), "client_hard_specs": q(0), "compliance_or_nfr": q(0), "has_ux": q(0),
         "ux_views": q(0), "prototype": q(0), "research_items": q(0), "external_integrations": q(1)}


def codes(result, severity=None):
    return [i.code for i in result.issues if severity is None or i.severity == severity]


def line(result, key):
    return next(l for l in result.lines if l.key == key)


def config_with(kinds=("greenfield", "brownfield", "audit"), **updates):
    raw = raw_config(kinds)
    for path, value in updates.items():
        target = raw
        *parents, last = path.split("__")
        for part in parents:
            target = target[int(part)] if isinstance(target, list) else target[part]
        target[last] = value
    return SoftwareDevelopmentConfig.model_validate(raw)


def test_planning_only_quote_equals_legacy_fee():
    config = hoyack_config(("greenfield",))
    result = calculate_quote(QuoteRequest(quantities=GREEN), config, costs())
    expected = price_planning_scope(PlanningScopeInputs(engagement_kind="greenfield", **SCOPES["typical_saas"]), billing_rate=150)
    assert result.state == "calculated", result.issues
    fee = line(result, "planning_fee")
    assert fee.amount == D(str(expected.fixed_fee)) and fee.quantity == D(int(expected.billed_hours))
    assert fee.unit_price == D(150) and fee.billing == "one_time" and fee.category == "planning" and fee.unit == "hour"
    assert result.totals.one_time == fee.amount and result.totals.recurring_monthly == 0 and result.totals.usage_estimate_monthly == 0
    included = [l for l in result.lines if l.included_in == "planning_fee"]
    assert {l.key for l in included} == {f"planning:{i.key}" for i in expected.line_items if i.included}
    assert all(l.amount == 0 and l.unit_price == 0 and l.unit == "hour" for l in included)
    assert legacy.IMPLEMENTATION_PRICING_NOTE in result.assumptions
    assert f"Planning runs about {expected.timeline_weeks} weeks." in result.assumptions
    # planning cost = raw hours x the rate role's hourly cost
    assert fee.cost == (D(str(expected.raw_hours)) * D(90)).quantize(D("0.01"))
    assert result.internal.one_time_cost == fee.cost and result.internal.blended_margin is not None
    assert result.internal.break_even_monthly_labor_hours is None and result.internal.commitment_exposure == 0


@pytest.mark.parametrize("kind,tier,billing,factor,ceiling,scope_name", MATRIX)
def test_no_implementation_line_ever(kind, tier, billing, factor, ceiling, scope_name):
    """AC-12: over the Task 3 matrix, no line prices implementation; the implementation (or audit) note is stated."""
    config = hoyack_config()
    config = config.model_copy(update={"planning": catalog_with(factor, ceiling)})
    inputs = PlanningScopeInputs(engagement_kind=kind, tier=tier, **SCOPES[scope_name])
    quantities = {k: q(v) for k, v in decimal_scope(inputs).items()}
    quantities.update(repository_access=q(1), expected_monthly_hours=q(60), tm_hours=q(10))
    if kind == "brownfield" and quantities["repos_or_locations"].value == 0:
        quantities["repos_or_locations"] = q(2)
    choices = {"engagement_kind": kind, "billing": billing, **({"tier": tier} if tier else {})}
    request = QuoteRequest(quantities=quantities, choices=choices, selected_optional=["ongoing_engineering", "tm_engineering"])
    result = calculate_quote(request, config, costs())
    assert all(l.key.startswith(PREFIXES) for l in result.lines)
    note = legacy.AUDIT_PRICING_NOTE if kind == "audit" else legacy.IMPLEMENTATION_PRICING_NOTE
    assert note in result.assumptions
    if result.state != "invalid":
        assert result.lines and result.lines[0].key == "planning_fee"


def test_rate_not_set_is_invalid():
    config = config_with(("greenfield",), roles__0__bill_rate=None)
    result = calculate_quote(QuoteRequest(quantities=GREEN), config, costs())
    assert result.state == "invalid" and "planning_rate_not_set" in codes(result, "error")
    assert result.lines == [] and result.totals.one_time == 0 and result.totals.first_year_value == 0


def test_audit_not_allowed_on_greenfield():
    config = hoyack_config(("greenfield",))
    result = calculate_quote(QuoteRequest(quantities=GREEN, choices={"engagement_kind": "audit"}), config, costs())
    assert result.state == "invalid" and "choice_not_allowed" in codes(result, "error") and result.lines == []
    huge = calculate_quote(QuoteRequest(quantities=GREEN, choices={"tier": "huge"}), config, costs())
    assert huge.state == "invalid" and "unknown_choice" in codes(huge, "error") and huge.lines == []


def test_unknown_choice_key():
    config = hoyack_config(("greenfield",))
    result = calculate_quote(QuoteRequest(quantities=GREEN, choices={"colour": "blue"}), config, costs())
    assert result.state == "invalid"
    issue = next(i for i in result.issues if i.code == "unknown_choice")
    assert issue.path == "choices/colour" and issue.severity == "error"
    billing = calculate_quote(QuoteRequest(quantities=GREEN, choices={"billing": "monthly"}), config, costs())
    assert billing.state == "invalid" and "unknown_choice" in codes(billing)


def test_unknown_component():
    result = calculate_quote(QuoteRequest(quantities=GREEN, selected_optional=["nope"]), hoyack_config(("greenfield",)), costs())
    assert result.state == "invalid" and "unknown_component" in codes(result, "error")


def test_block_with_overage_estimate():
    config = hoyack_config(("brownfield",))
    result = calculate_quote(QuoteRequest(quantities=BROWN, selected_optional=["ongoing_engineering"]), config, costs())
    assert result.state == "calculated", result.issues
    block = line(result, "block:ongoing_engineering")
    assert block.billing == "recurring_monthly" and block.quantity == 1 and block.amount == D(6000) and block.optional
    assert block.cost == D("5400.00")  # 60 workload hours x 90
    overage = line(result, "overage:ongoing_engineering")
    assert overage.billing == "usage" and overage.quantity == D(20) and overage.unit_price == D(175)
    assert overage.amount == D("3500.00")
    assert result.totals.recurring_monthly == D(6000) and result.totals.usage_estimate_monthly == D("3500.00")
    keys = [l.key for l in result.lines]
    assert keys.index("planning_fee") < keys.index("block:ongoing_engineering") < keys.index("overage:ongoing_engineering")
    # the role's bill rate when the block sets no overage rate
    no_rate = config_with(("brownfield",), capacity_blocks__0__overage_rate=None)
    fallback = calculate_quote(QuoteRequest(quantities=BROWN, selected_optional=["ongoing_engineering"]), no_rate, costs())
    assert line(fallback, "overage:ongoing_engineering").unit_price == D(150)
    # no overage line at or below the included hours; an unselected block lists nothing
    low = calculate_quote(QuoteRequest(quantities=dict(BROWN, expected_monthly_hours=q(30)), selected_optional=["ongoing_engineering"]), config, costs())
    assert [l.key for l in low.lines if l.key.startswith("overage:")] == []
    none = calculate_quote(QuoteRequest(quantities=BROWN), config, costs())
    assert [l.key for l in none.lines if not l.key.startswith("planning")] == []


def test_tm_line_needs_hours_when_selected():
    config = hoyack_config(("greenfield",))
    missing = calculate_quote(QuoteRequest(quantities=GREEN, selected_optional=["tm_engineering"]), config, costs())
    assert missing.state == "needs_input" and "quantity_unknown" in codes(missing)
    assert not any(l.key.startswith("tm:") for l in missing.lines)
    unselected = calculate_quote(QuoteRequest(quantities=GREEN), config, costs())
    assert unselected.state == "calculated" and "quantity_unknown" not in codes(unselected)
    assert not any(l.key.startswith("tm:") for l in unselected.lines)
    priced = calculate_quote(QuoteRequest(quantities=dict(GREEN, tm_hours=q(10)), selected_optional=["tm_engineering"]), config, costs())
    tm = line(priced, "tm:tm_engineering")
    assert tm.billing == "usage" and tm.quantity == D(10) and tm.unit_price == D(150) and tm.amount == D("1500.00")
    assert priced.totals.usage_estimate_monthly == D("1500.00")


def test_discount_applies_to_fee_and_blocks_not_usage():
    config = hoyack_config(("brownfield",))
    base = calculate_quote(QuoteRequest(quantities=BROWN, selected_optional=["ongoing_engineering"]), config, costs())
    off = calculate_quote(QuoteRequest(quantities=BROWN, selected_optional=["ongoing_engineering"], discount_percent=D(10)), config, costs())
    assert off.state == "calculated"
    assert line(off, "planning_fee").amount == (line(base, "planning_fee").amount * D("0.9")).quantize(D("0.01"))
    assert line(off, "block:ongoing_engineering").amount == D("5400.00")
    assert line(off, "overage:ongoing_engineering").amount == line(base, "overage:ongoing_engineering").amount
    capped = config_with(("brownfield",), policies={"max_discount_percent": "5"})
    over = calculate_quote(QuoteRequest(quantities=BROWN, discount_percent=D(10)), capped, costs())
    assert over.state == "invalid" and "discount_exceeds_maximum" in codes(over, "error")


@pytest.mark.parametrize("mode", ["firm", "indicative"])
def test_brownfield_assessment_first_prices_assessment_only(mode):
    config = hoyack_config(("brownfield",))
    quantities = dict(BROWN, repos_or_locations=q(3, "estimated"))
    request = QuoteRequest(quantities=quantities, mode=mode, selected_optional=["ongoing_engineering"])
    result = calculate_quote(request, config, costs())
    assert result.state == "calculated", result.issues
    scope = {k: v.value for k, v in quantities.items()}
    expected = price_planning(config.planning, scope, kind="brownfield", tier="poc", billing="catalog_tier", rate=D(150),
                              only_items=["intake", "inventory", "inventory_loc"])
    fee = line(result, "planning_fee")
    assert fee.amount == expected.fee and fee.quantity == expected.billed_hours
    assert not any(l.key.startswith(("block:", "overage:", "tm:")) for l in result.lines)
    assert {l.key for l in result.lines if l.included_in} == {f"planning:{k.key}" for k in expected.lines}
    warning = next(i for i in result.issues if i.code == "assessment_first")
    assert warning.severity == "warning" and warning.path == "quantities/repos_or_locations"
    conditional = [i for i in result.issues if i.code == "conditional_scope"]
    assert len(conditional) == 1 and conditional[0].severity == "info" and "Ongoing engineering" in conditional[0].message
    assert ASSESSMENT_SENTENCE in result.assumptions
    # unconfirmed access goes assessment-first too, warned at the access flag
    no_access = calculate_quote(QuoteRequest(quantities=dict(BROWN, repository_access=q(1, "extracted")), mode=mode), config, costs())
    assert next(i for i in no_access.issues if i.code == "assessment_first").path == "quantities/repository_access"
    assert no_access.state == "calculated"


def test_assessment_first_drops_items_with_unknown_driver():
    config = hoyack_config(("brownfield",))
    result = calculate_quote(QuoteRequest(quantities=dict(BROWN, repos_or_locations=unknown())), config, costs())
    assert result.state == "calculated" and "planning:inventory" not in [l.key for l in result.lines]
    assert "planning:intake" in [l.key for l in result.lines]


def test_audit_repos_unknown_needs_input_and_zero_is_incoherent():
    config = hoyack_config(("audit",))
    base = dict(BROWN, approx_loc_k=q(100))
    missing = calculate_quote(QuoteRequest(quantities=dict(base, repos_or_locations=unknown())), config, costs())
    assert missing.state == "needs_input" and "assessment_first" not in codes(missing)
    zero = calculate_quote(QuoteRequest(quantities=dict(base, repos_or_locations=q(0))), config, costs())
    assert zero.state == "invalid" and "scope_incoherent" in codes(zero, "error")
    priced = calculate_quote(QuoteRequest(quantities=base), config, costs())
    assert priced.state == "calculated" and legacy.AUDIT_PRICING_NOTE in priced.assumptions


def test_firm_refuses_estimated_required_driver():
    config = hoyack_config(("greenfield",))
    firm = calculate_quote(QuoteRequest(quantities=dict(GREEN, functional_areas=q(12, "estimated")), mode="firm"), config, costs())
    assert firm.state == "invalid" and "quantity_not_confirmed" in codes(firm, "error")
    indicative = calculate_quote(QuoteRequest(quantities=dict(GREEN, functional_areas=q(12, "estimated"))), config, costs())
    assert indicative.state == "calculated"
    assert any("Functional areas (12 area) is estimated" in a for a in indicative.assumptions)


def test_flag_not_boolean_and_over_ceiling():
    config = hoyack_config(("greenfield",))
    flag = calculate_quote(QuoteRequest(quantities=dict(GREEN, has_ux=q(2))), config, costs())
    assert flag.state == "invalid" and "flag_not_boolean" in codes(flag, "error")
    big = calculate_quote(QuoteRequest(quantities=dict(GREEN, functional_areas=q(5000))), config, costs())
    assert big.state == "invalid" and "planning_over_ceiling" in codes(big, "error")


def test_historical_band_info_only_with_both_ends():
    one_end = config_with(("greenfield",), planning__rules__historical_fee_band_low="1")
    assert "planning_fee_outside_historical_band" not in codes(calculate_quote(QuoteRequest(quantities=GREEN), one_end, costs()))
    both = config_with(("greenfield",), planning__rules__historical_fee_band_low="1", planning__rules__historical_fee_band_high="2")
    result = calculate_quote(QuoteRequest(quantities=GREEN), both, costs())
    assert result.state == "calculated"
    assert [i.severity for i in result.issues if i.code == "planning_fee_outside_historical_band"] == ["info"]


def test_missing_cost_blocks():
    result = calculate_quote(QuoteRequest(quantities=GREEN), hoyack_config(("greenfield",)), costs(role_cost("engineer")))
    assert result.state == "invalid" and "cost_missing" in codes(result, "error")


def test_missing_cost_blocks_when_selected_line_uses_second_role_sharing_a_labor_role():
    raw = raw_config(("greenfield", "brownfield"))  # the capacity block uses the first engineer role
    raw["roles"].append({"key": "engineer_two", "name": "Engineer two", "labor_role": "engineer", "bill_rate": "150"})
    raw["time_and_materials"][0]["role"] = "engineer_two"
    raw["policies"] = {"missing_cost": "block"}
    config = SoftwareDevelopmentConfig.model_validate(raw)
    request = QuoteRequest(quantities=dict(GREEN, tm_hours=q(10)), selected_optional=["tm_engineering"])
    result = calculate_quote(request, config, costs(role_cost("delivery_lead")))
    assert result.state == "invalid" and "cost_missing" in codes(result, "error")
    assert not any(l.key.startswith("tm:") for l in result.lines)


def test_totals_follow_managed_services_formulas():
    config = hoyack_config(("brownfield",))
    result = calculate_quote(QuoteRequest(quantities=BROWN, selected_optional=["ongoing_engineering"], term_months=6), config, costs())
    t = result.totals
    assert t.term_months == 6 and t.contract_value == t.recurring_monthly * 6 + t.one_time
    assert t.first_year_value == t.recurring_monthly * 6 + t.one_time
    open_term = calculate_quote(QuoteRequest(quantities=BROWN, selected_optional=["ongoing_engineering"]), config, costs()).totals
    assert open_term.contract_value is None and open_term.first_year_value == open_term.recurring_monthly * 12 + open_term.one_time
    assert set(result.internal.margin_by_category) == {"planning", "capacity"}


def test_public_projection_drops_costs():
    config = hoyack_config(("brownfield",))
    result = calculate_quote(QuoteRequest(quantities=dict(BROWN, repos_or_locations=q(3, "estimated"))), config, costs())
    public = public_projection(result)

    def keys(value):
        if isinstance(value, dict):
            for k, v in value.items():
                yield k
                yield from keys(v)
        elif isinstance(value, list):
            for v in value:
                yield from keys(v)

    found = set(keys({k: v for k, v in public.items() if k != "quantities"}))
    assert not found & {"cost", "margin", "hourly_cost", "internal", "cost_snapshot"}
    assert [i["code"] for i in public["issues"]] == codes(result)


def test_same_inputs_same_hash():
    config = hoyack_config(("greenfield",))
    first = calculate_quote(QuoteRequest(quantities=GREEN), config, costs())
    second = calculate_quote(QuoteRequest(quantities=GREEN), config, costs())
    assert first.content_hash and first.content_hash == second.content_hash
    other = calculate_quote(QuoteRequest(quantities=dict(GREEN, functional_areas=q(13))), config, costs())
    assert other.content_hash != first.content_hash


def test_choices_echoed():
    config = hoyack_config()
    choices = {"engagement_kind": "greenfield", "tier": "sprint", "billing": "actual_hours"}
    result = calculate_quote(QuoteRequest(quantities=GREEN, choices=choices), config, costs())
    assert result.choices == choices and result.state == "calculated"
    bad = calculate_quote(QuoteRequest(quantities=GREEN, choices={"tier": "huge"}), config, costs())
    assert bad.choices == {"tier": "huge"}


def test_every_emitted_code_is_listed():
    config = hoyack_config()
    requests = [
        QuoteRequest(quantities=GREEN, choices={"x": "y", "tier": "huge", "engagement_kind": "audit"}, selected_optional=["nope"],
                     discount_percent=D(100), term_months=0, complexity=["c"]),
        QuoteRequest(quantities=dict(BROWN, repos_or_locations=q(3, "estimated")), choices={"engagement_kind": "brownfield"},
                     selected_optional=["ongoing_engineering", "tm_engineering"]),
        QuoteRequest(quantities=dict(GREEN, has_ux=q(3), functional_areas=q(-1)), mode="firm"),
        QuoteRequest(quantities={}, mode="firm"),
    ]
    banded = config_with(planning__rules__historical_fee_band_low="1", planning__rules__historical_fee_band_high="2",
                         roles__0__bill_rate=None)
    floored = config_with(planning__rules__historical_fee_band_low="1", planning__rules__historical_fee_band_high="2",
                          policies={"margin_floor": "0.99", "missing_cost": "warn"})
    requests.append(QuoteRequest(quantities=dict(BROWN, repos_or_locations=q(3, "estimated")), mode="firm",
                                 choices={"engagement_kind": "brownfield"}, selected_optional=["ongoing_engineering"]))
    requests.append(QuoteRequest(quantities=dict(GREEN, functional_areas=q(12, "estimated")), mode="firm"))
    requests.append(QuoteRequest(quantities=GREEN, discount_percent=D(5)))
    emitted: set[str] = set()
    for config_used in (config, banded, floored):
        for snapshot in (costs(role_cost("engineer")), costs()):
            for request in requests:
                result = calculate_quote(request, config_used, snapshot)
                emitted |= set(codes(result))
                assert set(codes(result)) <= set(ISSUE_CODES), set(codes(result)) - set(ISSUE_CODES)
    assert {"assessment_first", "conditional_scope", "quantity_not_confirmed", "planning_fee_outside_historical_band",
            "margin_below_floor", "margin_unverifiable"} <= emitted
    for code in ("planning_rate_not_set", "price_not_configured", "percent_out_of_range", "cost_missing", "cost_stale",
                 "mixed_currency", "unknown_choice", "choice_not_allowed", "assessment_first", "conditional_scope",
                 "flag_not_boolean", "quantity_not_confirmed", "planning_fee_outside_historical_band", "unknown_component",
                 "scope_incoherent", "planning_over_ceiling", "discount_exceeds_maximum", "quantity_unknown",
                 "margin_below_floor", "margin_unverifiable"):
        assert code in ISSUE_CODES
    assert len(ISSUE_CODES) == len(set(ISSUE_CODES))


def test_messages_name_no_figures():
    config = config_with(("brownfield",), policies={"max_discount_percent": "5"})
    result = calculate_quote(QuoteRequest(quantities=dict(BROWN, repos_or_locations=q(3, "estimated")), discount_percent=D(7)),
                             config, costs())
    for issue in result.issues:
        for figure in ("150", "6000", "175", "90", "7", "5"):
            assert figure not in issue.message and figure not in issue.remediation, issue


def test_conditional_scope_names_only_scope_the_full_catalog_would_price():
    config = hoyack_config(("brownfield",))
    result = calculate_quote(QuoteRequest(quantities=dict(BROWN, repos_or_locations=q(3, "estimated"))), config, costs())
    message = next(i for i in result.issues if i.code == "conditional_scope").message
    labels = {i.key: i.label for i in config.planning.items}
    assert labels["frd"] in message
    for key in ("client_spec_alignment", "nfr", "ux_spec", "ux_views", "prototype", "research"):
        assert labels[key] not in message, key
    for key in ("intake", "inventory", "inventory_loc"):  # priced by the assessment
        assert labels[key] not in message, key
    confirmed = calculate_quote(QuoteRequest(quantities=BROWN), config, costs())
    full = {l.name for l in confirmed.lines if l.included_in} - {labels[k] for k in ("intake", "inventory", "inventory_loc")}
    assert all(name in message for name in full)


def test_margin_floor_as_managed_services():
    below = config_with(("greenfield",), policies={"margin_floor": "0.9"})
    result = calculate_quote(QuoteRequest(quantities=GREEN), below, costs())
    assert result.state == "needs_approval"
    issue = next(i for i in result.issues if i.code == "margin_below_floor")
    assert issue.severity == "approval_required" and issue.path == "policies/margin_floor"
    at_or_above = config_with(("greenfield",), policies={"margin_floor": "0.4"})  # cost 90 against rate 150: margin 0.4
    ok = calculate_quote(QuoteRequest(quantities=GREEN), at_or_above, costs())
    assert ok.state == "calculated" and not {"margin_below_floor", "margin_unverifiable"} & set(codes(ok))
    warn = config_with(("greenfield",), policies={"margin_floor": "0.4", "missing_cost": "warn"})
    unverifiable = calculate_quote(QuoteRequest(quantities=GREEN, discount_percent=D(5)), warn, costs(role_cost("engineer")))
    assert unverifiable.state == "needs_approval" and "cost_missing" in codes(unverifiable, "warning")
    assert [i.severity for i in unverifiable.issues if i.code == "margin_unverifiable"] == ["approval_required"]
    # needs_input wins over needs_approval
    pending = calculate_quote(QuoteRequest(quantities=GREEN, selected_optional=["tm_engineering"]), below, costs())
    assert pending.state == "needs_input"


def test_assessment_first_workload_agrees_with_priced_planning_lines():
    """AC-13 main case: brownfield, repository count unknown. The workload covers the same items the quote priced."""
    config = hoyack_config(("brownfield",))
    result = calculate_quote(QuoteRequest(quantities=dict(BROWN, repos_or_locations=unknown())), config, costs())
    assert result.state == "calculated" and result.workload.lines
    fee = line(result, "planning_fee")
    priced = {l.key.removeprefix("planning:"): l.quantity for l in result.lines if l.included_in}
    planning = [w for w in result.workload.lines if w.activity_key.startswith("planning:")]
    assert {w.activity_key.removeprefix("planning:") for w in planning if w.category != "review"} == set(priced)
    hours = sum((w.hours for w in planning), D(0))
    assert result.workload.one_time_hours == hours and hours > 0
    # hours and cost agree with what the quote priced (every planning hour is the delivery lead's, at 90 an hour)
    assert fee.cost == (hours * D(90)).quantize(D("0.01")) == result.internal.one_time_cost
    assert sum((w.cost for w in planning), D(0)) == fee.cost
