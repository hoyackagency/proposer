"""Categories are tenant vocabulary (Plan 2, B1): a slug, not an IT list. Only ``on_call`` keeps a meaning."""
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.offer_templates.contracts import CostEntry
from app.offer_templates.managed_services import TEMPLATE_VERSION
from app.offer_templates.managed_services.config import ManagedServicesConfig
from app.offer_templates.managed_services.template import ManagedServicesTemplate
from app.services.offer_templates.lifecycle import canonical
from tests import managed_services_fixtures as fx
from tests.offer_template_api import clients, make_templated, offer_templates_on  # noqa: F401
from tests.settings_fixtures import ACME, http, signed_in  # noqa: F401

T = ManagedServicesTemplate()
LAWN = {
    "commercial_template": "managed_services", "currency": "USD",
    "drivers": [{"key": "properties", "label": "Properties", "unit": "property", "classification": "property"}],
    "components": [
        {"key": "mowing", "name": "Mowing and edging", "category": "grounds", "unit": "property",
         "quantity": {"kind": "driver", "driver": "properties"}, "price": {"kind": "fixed_rate", "unit_price": "180"},
         "cost": {"kind": "fixed", "unit_cost": "40"}}],
    "activities": [
        {"key": "spring_cleanup", "name": "Spring clean-up", "category": "seasonal", "role_key": "crew",
         "method": {"kind": "per_unit", "driver": "properties", "hours_per_unit": "2"}}],
    "package": {"name": "Grounds care", "price": {"kind": "target_margin", "margin": "0.5"}},
    "policies": {"margin_floor": "0.3"}, "terms": {},
}
# Stored configuration hash re-recorded in Plan 2b Task 3 (samples now carry default_scenarios); priced preview hash re-recorded for engine ot-3 in Plan 3 Task 1 (only engine_version moved), earlier for ot-2 (WorkloadLine gained complexity_multiplier in Task 2); managed_it's preview hash again in Task 8 (a margin line now names its margin_source; the stored configuration hashes are untouched).
SAMPLE_HASHES = {
    "managed_devops": ("514553e65a4ea933ed523502f3559d82c5b31c8bdec74e39be5985ff841eb6be", "5b157fe1a6333147c750f10bc22698f1798e176417b4dd9195d9ae944ed330cb"),
    "managed_it": ("f281af9d6b7bdf7cc585ee46cbf4f25ce1d74824729bfd7de965a3a8ef7ae7a2", "482490f47b569d388d3e2435c6ac013b5a89cccc3be5f27a6f44396fa785044d"),
}


def sample_quote(sample):
    """The sample with every number filled, every optional component selected and every cost known, priced for 3 of each."""
    config = T.parse_config(fx.fill_numbers(sample.config))
    entries = [fx.role(a.role_key, "50") for a in config.activities] + [
        CostEntry(allocation_key=c.cost_key, unit_cost=D("5"), currency="USD", source="cost_version")
        for c in config.components if c.cost.kind == "catalog"]
    request = fx.request(quantities=fx.qty(**{d.key: 3 for d in config.drivers}),
                         selected_optional=[c.key for c in config.components if c.requirement == "optional"])
    return T.calculate_quote(request, config, fx.costs(*entries))


def test_a_configuration_outside_it_parses_validates_quotes_and_hashes():
    config = T.parse_config(LAWN)
    assert (config.drivers[0].classification, config.components[0].category, config.activities[0].category) == (
        "property", "grounds", "seasonal")
    costs = fx.costs(fx.role("crew", "30"))
    assert T.validate_offer(config, costs).issues == []
    quote = T.calculate_quote(fx.request(quantities=fx.qty(properties=10)), config, costs)
    assert quote.state == "calculated" and [i for i in quote.issues if i.severity == "error"] == []
    assert {line.key: line.category for line in quote.lines} == {"package": "package", "mowing": "grounds"}
    assert quote.workload.hours_by_category == {"seasonal": D("20")} and set(quote.internal.margin_by_category) == {"package", "grounds"}
    again = T.calculate_quote(fx.request(quantities=fx.qty(properties=10)), T.parse_config(LAWN), costs)
    assert len(quote.content_hash) == 64 and again.content_hash == quote.content_hash


@pytest.mark.parametrize("path, value", [
    (("drivers", 0, "classification"), "Property"), (("drivers", 0, "classification"), "9lives"),
    (("drivers", 0, "classification"), "a" * 41), (("drivers", 0, "classification"), ""),
    (("components", 0, "category"), "lawn care"), (("components", 0, "category"), "package"),
    (("activities", 0, "category"), "on-call"), (("activities", 0, "category"), 3)])
def test_a_category_that_is_not_a_slug_is_refused_at_its_field(path, value):
    raw = T.parse_config(LAWN).model_dump(mode="json")
    raw[path[0]][path[1]][path[2]] = value
    with pytest.raises(ValidationError) as refused:
        T.parse_config(raw)
    assert [e["loc"] for e in refused.value.errors()] == [path]


def test_the_longest_slug_and_every_old_literal_still_parse():
    schema = T.configuration_schema()["$defs"]
    old = {"Driver": ("classification", ["user", "endpoint", "server", "network", "site", "license", "resource", "usage", "custom"]),
           "Component": ("category", ["end_user_support", "endpoints", "infrastructure", "networking", "office_equipment",
                                      "productivity", "management_protection", "data_protection", "telecom", "it_operations",
                                      "transition", "devops", "custom"]),
           "LaborActivity": ("category", ["reactive", "proactive", "strategic", "onsite", "on_call", "onboarding"])}
    for model, (field, values) in old.items():
        spec = schema[model]["properties"][field]
        assert spec["examples"] == values and spec["pattern"] == "^[a-z][a-z0-9_]{0,39}$" and "enum" not in spec, model
    for section, (field, values) in zip(("drivers", "components", "activities"), old.values()):
        for value in (*values, "a" + "9" * 39):
            raw = T.parse_config(LAWN).model_dump(mode="json")
            raw[section][0][field] = value
            assert getattr(getattr(T.parse_config(raw), section)[0], field) == value


def test_the_template_is_named_for_any_recurring_service_and_keeps_its_key_and_version():
    assert (T.key, T.version, TEMPLATE_VERSION, T.name) == ("managed_services", "1.0.0", "1.0.0", "Managed and recurring services")
    assert " IT" not in T.description and "MSP" not in T.description and T.description
    assert ManagedServicesConfig().package is None                          # the default configuration is unchanged


def test_on_call_is_the_only_category_with_a_meaning():
    raw = {**LAWN, "terms": {"service_window": "24/7"}}
    assert "on_call" not in {a["category"] for a in raw["activities"]}
    codes = [i.code for i in T.validate_offer(T.parse_config(raw), fx.costs(fx.role("crew", "30"))).issues]
    covered = {**raw, "activities": [{**raw["activities"][0], "category": "on_call"}]}
    assert codes and codes != [i.code for i in T.validate_offer(T.parse_config(covered), fx.costs(fx.role("crew", "30"))).issues]


@pytest.mark.parametrize("sample", T.samples(), ids=lambda s: s.sample_key)
def test_a_shipped_sample_parses_and_hashes_as_before(sample):
    stored, preview = SAMPLE_HASHES[sample.sample_key]
    assert canonical(T.parse_config(sample.config).model_dump(mode="json"))[1] == stored
    quote = sample_quote(sample)
    assert quote.state == "calculated" and quote.content_hash == preview


def test_an_invalid_slug_is_a_422_at_the_fields_path(signed_in, db_session, offer_templates_on):
    make_templated(db_session, "lawn", organization_id=ACME, commercial_template="managed_services",
                   template_version=TEMPLATE_VERSION, config=LAWN)
    member, url = clients(signed_in).member, "/api/v1/offerings/lawn/commercial"
    assert member.get(url).json()["config"]["components"][0]["category"] == "grounds"
    bad = {**LAWN, "components": [{**LAWN["components"][0], "category": "Lawn Care"}]}
    refused = member.put(url, json={"config": bad, "expected_revision": 1})
    assert refused.status_code == 422 and refused.json()["code"] == "invalid_config"
    assert [i["path"] for i in refused.json()["issues"]] == ["components/0/category"]
    saved = member.put(url, json={"config": LAWN, "expected_revision": 1})
    assert saved.status_code == 200 and saved.json()["config"]["activities"][0]["category"] == "seasonal"
    assert member.post(url + "/validate").status_code == 200
