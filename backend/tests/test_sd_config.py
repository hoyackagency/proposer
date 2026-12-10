from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.offer_templates.software_development import TEMPLATE_VERSION
from app.offer_templates.software_development.config import (
    BlocksOver,
    Once,
    PerDriver,
    SoftwareDevelopmentConfig,
)
from app.offer_templates.software_development.validation import validate_config
from tests import sd_fixtures as fx


def codes(result):
    return [(i.code, i.path, i.severity) for i in result.issues]


def test_filled_config_parses_and_validates_ok():
    config = fx.hoyack_config()
    result = validate_config(config, fx.costs())
    assert result.issues == [] and result.ok
    assert TEMPLATE_VERSION == "1.0.0" and config.currency == "USD"
    items = {i.key: i for i in config.planning.items}
    assert isinstance(items["intake"].quantity, Once) and isinstance(items["ux_views"].quantity, PerDriver)
    assert items["frd"].quantity == BlocksOver(driver="functional_areas", threshold=D(5), block_size=D(5))
    assert items["inventory_loc"].quantity.divisor == D(100) and items["prototype"].when == ["prototype"]
    assert items["prds"].omit_tiers == ["poc"] and config.rate_role().bill_rate == D(150)


@pytest.mark.parametrize("kinds", [("greenfield",), ("brownfield", "audit")])
def test_fixture_kinds_validate_ok(kinds):
    config = fx.hoyack_config(kinds)
    assert config.default_engagement_kind == kinds[0]
    assert validate_config(config, fx.costs()).ok


@pytest.mark.parametrize("mutate, message", [
    (lambda r: r["planning"]["items"][5]["quantity"].update(driver="seats"), "unknown driver: seats"),
    (lambda r: r["capacity_blocks"][0].update(expected_hours_driver="seats"), "unknown driver: seats"),
    (lambda r: r["time_and_materials"][0].update(hours_driver="seats"), "unknown driver: seats"),
    (lambda r: r["planning"].update(rate_role="architect"), "unknown role: architect"),
    (lambda r: r["capacity_blocks"][0].update(role="architect"), "unknown role: architect"),
    (lambda r: r["time_and_materials"][0].update(role="architect"), "unknown role: architect"),
    (lambda r: r["roles"][1].update(labor_role=" "), "role engineer has no labor_role"),
    (lambda r: r["drivers"].append(r["drivers"][0]), "duplicate driver key: functional_areas"),
    (lambda r: r["planning"]["items"].append(r["planning"]["items"][0]), "duplicate planning item key: intake"),
    (lambda r: r["roles"].append(r["roles"][0]), "duplicate role key: delivery_lead"),
    (lambda r: r["capacity_blocks"].append(r["capacity_blocks"][0]), "duplicate capacity block key"),
    (lambda r: r["planning"]["items"][5]["quantity"].update(driver="has_ux"), "driver has_ux must be a count driver"),
    (lambda r: r["planning"]["items"][1]["quantity"].update(block_size="0"), "block_size must be above zero"),
    (lambda r: r["planning"]["items"][11]["quantity"].update(divisor="0"), "divisor must be above zero"),
    (lambda r: r["planning"]["items"][1]["quantity"].update(block_size="-1"), "block_size must be above zero"),
    (lambda r: r["planning"]["items"][0].update(vendor="x"), "Extra inputs are not permitted"),
    (lambda r: r["planning"]["items"][0]["quantity"].update(kind="per_seat"), "does not match any of the expected tags"),
    (lambda r: r.update(engagement_kinds=[]), "at least one kind"),
    (lambda r: r.update(currency="dollars"), "currency"),
])
def test_structure_errors_are_pydantic_errors(mutate, message):
    raw = fx.raw_config(); mutate(raw)
    with pytest.raises(ValidationError, match=message):
        SoftwareDevelopmentConfig.model_validate(raw)


def test_unknown_driver_reference_names_key():
    raw = fx.raw_config(); raw["planning"]["items"][1]["quantity"]["driver"] = "areas"
    with pytest.raises(ValidationError, match="unknown driver: areas"):
        SoftwareDevelopmentConfig.model_validate(raw)


def test_when_must_name_flag_driver():
    raw = fx.raw_config(); raw["planning"]["items"][2]["when"] = ["functional_areas"]
    with pytest.raises(ValidationError, match="driver functional_areas must be a flag driver"):
        SoftwareDevelopmentConfig.model_validate(raw)
    raw["planning"]["items"][2]["when"] = ["nope"]
    with pytest.raises(ValidationError, match="unknown driver: nope"):
        SoftwareDevelopmentConfig.model_validate(raw)


def test_default_kind_must_be_allowed():
    raw = fx.raw_config(("greenfield",)); raw["default_engagement_kind"] = "audit"
    with pytest.raises(ValidationError, match="default_engagement_kind audit is not in engagement_kinds"):
        SoftwareDevelopmentConfig.model_validate(raw)


def test_assessment_items_must_exist():
    raw = fx.raw_config(); raw["assessment"]["items"] = ["intake", "survey"]
    with pytest.raises(ValidationError, match="unknown planning item: survey"):
        SoftwareDevelopmentConfig.model_validate(raw)


def test_assessment_drivers_are_required_only_for_existing_systems():
    raw = fx.raw_config(("greenfield",))
    raw["drivers"] = [d for d in raw["drivers"] if d["key"] not in ("repos_or_locations", "repository_access")]
    raw["planning"]["items"] = [i for i in raw["planning"]["items"] if i["quantity"].get("driver") != "repos_or_locations"]
    assert SoftwareDevelopmentConfig.model_validate(raw)
    raw = fx.raw_config(); raw["assessment"]["access_flag"] = "functional_areas"
    with pytest.raises(ValidationError, match="driver functional_areas must be a flag driver"):
        SoftwareDevelopmentConfig.model_validate(raw)


def test_currency_upper_cased():
    raw = fx.raw_config(); raw["currency"] = "usd"
    assert SoftwareDevelopmentConfig.model_validate(raw).currency == "USD"


@pytest.mark.parametrize("field, value, message", [
    ("efficiency_factor", "0", "efficiency_factor must be above zero"),
    ("efficiency_factor", "-1", "efficiency_factor must be above zero"),
    ("sprint_hours", 1, "sprint_hours must be at least 2"),
    ("poc_floor_hours", 0, "poc_floor_hours must be above zero"),
    ("max_hours", 0, "max_hours must be above zero"),
])
def test_efficiency_factor_must_be_positive(field, value, message):
    raw = fx.raw_config(); raw["planning"]["rules"][field] = value
    with pytest.raises(ValidationError, match=message):
        SoftwareDevelopmentConfig.model_validate(raw)


def test_rate_not_set_is_issue_not_error():
    raw = fx.raw_config(); raw["roles"][0]["bill_rate"] = None
    config = SoftwareDevelopmentConfig.model_validate(raw)  # parses
    result = validate_config(config, fx.costs())
    assert ("planning_rate_not_set", "roles/0/bill_rate", "error") in codes(result) and not result.ok


def test_unset_rate_of_unused_role_is_not_an_issue():
    raw = fx.raw_config(("brownfield",)); raw["roles"][1]["bill_rate"] = None
    assert validate_config(SoftwareDevelopmentConfig.model_validate(raw), fx.costs()).ok


def test_time_and_materials_role_needs_a_rate():
    raw = fx.raw_config(("greenfield",)); raw["roles"][1]["bill_rate"] = None
    assert codes(validate_config(SoftwareDevelopmentConfig.model_validate(raw), fx.costs())) == [("price_not_configured", "roles/1/bill_rate", "warning")]


def test_capacity_block_needs_price_and_hours():
    for field in ("block_price", "included_hours"):
        raw = fx.raw_config(("brownfield",)); raw["capacity_blocks"][0][field] = None
        assert codes(validate_config(SoftwareDevelopmentConfig.model_validate(raw), fx.costs())) == [("price_not_configured", "capacity_blocks/0", "warning")]


def test_negative_numbers_are_issues():
    raw = fx.raw_config()
    raw["roles"][0]["bill_rate"] = "-1"
    raw["planning"]["items"][0]["fixed_hours"] = "-2"
    raw["planning"]["rules"]["review_iteration_pct"] = "-0.1"
    raw["capacity_blocks"][0]["overage_rate"] = "-5"
    raw["policies"] = {"margin_floor": "1", "max_discount_percent": "101", "stale_cost_days": -1}
    raw["terms"]["due_at_signing_percent"] = "120"
    result = validate_config(SoftwareDevelopmentConfig.model_validate(raw), fx.costs())
    assert {(c, p) for c, p, _ in codes(result)} == {
        ("negative_amount", "roles/0/bill_rate"), ("negative_amount", "planning/items/0/fixed_hours"),
        ("negative_amount", "planning/rules/review_iteration_pct"), ("negative_amount", "capacity_blocks/0/overage_rate"),
        ("margin_out_of_range", "policies/margin_floor"), ("discount_out_of_range", "policies/max_discount_percent"),
        ("negative_quantity", "policies/stale_cost_days"), ("percent_out_of_range", "terms/due_at_signing_percent")}


@pytest.mark.parametrize("policy, severity", [("block", "error"), ("warn", "warning")])
def test_missing_and_stale_costs_follow_the_policy(policy, severity):
    """The planning rate role's cost follows the policy; a role only optional lines use is a warning until one is selected."""
    raw = fx.raw_config(("greenfield",)); raw["policies"] = {"missing_cost": policy}
    config = SoftwareDevelopmentConfig.model_validate(raw)
    engineer = fx.role_cost("engineer")
    missing = validate_config(config, fx.costs(engineer))
    assert codes(missing) == [("cost_missing", "roles/0/labor_role", severity)]
    stale = fx.role_cost("delivery_lead").model_copy(update={"stale": True})
    assert codes(validate_config(config, fx.costs(stale, engineer))) == [("cost_stale", "roles/0/labor_role", severity)]
    unset = fx.role_cost("delivery_lead").model_copy(update={"unit_cost": None})
    assert codes(validate_config(config, fx.costs(unset, engineer))) == [("cost_missing", "roles/0/labor_role", severity)]
    assert codes(validate_config(config, fx.costs(fx.role_cost("delivery_lead")))) == [("cost_missing", "roles/1/labor_role", "warning")]


def test_unused_role_costs_are_not_required():
    raw = fx.raw_config(("brownfield",)); raw["capacity_blocks"] = []
    config = SoftwareDevelopmentConfig.model_validate(raw)
    assert validate_config(config, fx.costs(fx.role_cost("delivery_lead"))).ok  # engineer is used by nothing


def test_mixed_currency_is_reported_at_the_role():
    eur = fx.role_cost("delivery_lead").model_copy(update={"currency": "EUR"})
    result = validate_config(fx.hoyack_config(), fx.costs(eur, fx.role_cost("engineer")))
    assert codes(result) == [("mixed_currency", "roles/0/labor_role", "error")]


def test_oversize_configuration_is_refused_before_anything_else():
    raw = fx.raw_config(("greenfield",))
    raw["terms"]["exclusions"] = ["x"] * 101
    result = validate_config(SoftwareDevelopmentConfig.model_validate(raw), fx.costs())
    assert [i.code for i in result.issues] == ["too_many_terms_entries"]
    raw = fx.raw_config(("greenfield",))
    raw["roles"] += [{"key": f"r{n}", "name": "R", "labor_role": "x"} for n in range(501)]
    assert [i.code for i in validate_config(SoftwareDevelopmentConfig.model_validate(raw), fx.costs()).issues] == ["too_many_components"]
    raw = fx.raw_config(("greenfield",))
    raw["drivers"] += [{"key": f"d{n}", "label": "D", "unit": "u"} for n in range(2001)]
    assert [i.code for i in validate_config(SoftwareDevelopmentConfig.model_validate(raw), fx.costs()).issues] == ["too_many_activities"]


def test_messages_name_fields_not_figures():
    raw = fx.raw_config(); raw["roles"][0]["bill_rate"] = None; raw["roles"][1]["bill_rate"] = "-150"
    result = validate_config(SoftwareDevelopmentConfig.model_validate(raw), fx.costs())
    assert result.issues and not any(ch.isdigit() for i in result.issues for ch in i.message.replace("roles/", ""))


def test_dump_omits_defaults_and_round_trips():
    raw = fx.raw_config(("greenfield",)); raw["roles"][1]["bill_rate"] = None
    config = SoftwareDevelopmentConfig.model_validate(raw)
    dump = config.model_dump(mode="json")
    assert "capacity_blocks" not in dump and "policies" not in dump and "currency" not in dump
    assert "assessment" not in dump  # the default assessment policy is omitted
    assert "bill_rate" not in dump["roles"][1] and dump["roles"][0]["bill_rate"] == "150"
    assert dump["planning"]["items"][0]["quantity"] == {"kind": "once"} and "when" not in dump["planning"]["items"][0]
    assert "kind" not in dump["drivers"][0] and dump["drivers"][6]["kind"] == "flag"
    assert "historical_fee_band_low" not in dump["planning"]["rules"] and "payment_terms" not in dump["terms"]
    assert SoftwareDevelopmentConfig.model_validate(dump) == config
    blank = SoftwareDevelopmentConfig.model_validate({**raw, "assessment": {}})
    assert "assessment" not in blank.model_dump(mode="json")
