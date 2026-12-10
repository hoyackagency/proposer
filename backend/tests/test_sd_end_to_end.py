"""Software development through the offering-template routes: activation, import, preview, publish, blueprint, isolation."""
from decimal import Decimal as D

import pytest

from app.core.config import get_settings
from app.offer_templates.software_development.template import (
    SoftwareDevelopmentTemplate,
)
from app.schemas.planning import PlanningScopeInputs
from app.services.pricing.planning import price_planning_scope
from tests.quote_fixtures import all_keys
from tests.settings_fixtures import (  # noqa: F401  (fixtures)
    CLIENT_ORG,
    GLOBEX,
    http,
    person,
    signed_in,
    with_commercial,
)

API = "/api/v1"
T = SoftwareDevelopmentTemplate()
KEY = "software_development"
INTERNAL = {"cost", "margin", "internal", "cost_snapshot", "hourly_cost", "unit_cost"}
HOURLY = "83.25"
PREFIXES = ("planning", "block:", "overage:", "tm:")
GREEN = {"functional_areas": 12, "ux_views": 14, "external_integrations": 4, "research_items": 2,
         "has_ux": 1, "prototype": 1, "client_hard_specs": 0, "compliance_or_nfr": 1}
BROWN = {"functional_areas": 3, "repos_or_locations": 3, "approx_loc_k": 200, "repository_access": 1,
         "expected_monthly_hours": 60, "client_hard_specs": 0, "compliance_or_nfr": 0, "has_ux": 0,
         "ux_views": 0, "prototype": 0, "research_items": 0, "external_integrations": 1}


def ask(quantities, source="confirmed", **over):
    return {"quantities": {k: {"value": v, "source": source} for k, v in quantities.items()}, "mode": "firm",
            "as_of": "2026-12-01", **over}


def offering(key, tail=""):
    return f"{API}/offerings/{key}{tail}"


def lines(body):
    return {line["key"]: line for line in body["lines"]}


@pytest.fixture
def clients(signed_in, monkeypatch):
    monkeypatch.setattr(get_settings(), "offer_templates_enabled", True)
    owner, member = signed_in(person("owner")), signed_in(person("member"))
    assert owner.put(f"{API}/offering-templates/{KEY}/activation", json={"enabled": True}).status_code == 200
    for role in ("delivery_lead", "engineer"):
        assert owner.post(f"{API}/labor-roles", json={"key": role, "name": role, "hourly_cost": HOURLY}).status_code == 201
    return owner, member


def imported(client, sample, key, **over):
    body = {"sample_key": sample, "offering_key": key, "import_key": f"e2e-{key}", **over}
    answer = client.post(f"{API}/offerings/import-sample", json=body)
    assert answer.status_code == 201, answer.text
    return client.get(offering(key, "/commercial")).json()


def rated(client, draft, key, rate="150"):
    """Set the planning rate role's bill rate, as an owner would; return the saved draft."""
    config = draft["config"]
    config["roles"][0]["bill_rate"] = rate
    saved = client.put(offering(key, "/commercial"), json={"config": config, "expected_revision": draft["revision"]})
    assert saved.status_code == 200, saved.text
    return client.get(offering(key, "/commercial")).json()


def test_sd_activation_import_preview(clients):
    owner, member = clients
    listed = owner.get(f"{API}/offering-templates").json()
    assert {t["key"]: t["enabled"] for t in listed}[KEY] is True
    assert sorted(s["sample_key"] for s in owner.get(f"{API}/offering-templates/{KEY}/samples").json()) == [
        "brownfield_development", "greenfield_development", "orphan_adoption"]
    draft = imported(member, "greenfield_development", "green_dev")
    assert (draft["commercial_template"], draft["status"], draft["is_active"]) == (KEY, "draft", False)
    assert draft["config"]["roles"][0].get("bill_rate") is None
    unrated = member.post(offering("green_dev", "/quote-preview"), json=ask(GREEN))
    assert unrated.status_code == 200 and unrated.json()["state"] == "invalid"
    assert "planning_rate_not_set" in {i["code"] for i in unrated.json()["issues"]}
    rated(owner, draft, "green_dev")                         # only the planning rate: the engineer rate stays unset by design
    seen_by_member = member.post(offering("green_dev", "/quote-preview"), json=ask(GREEN))
    seen_by_owner = owner.post(offering("green_dev", "/quote-preview"), json=ask(GREEN))
    assert seen_by_member.status_code == seen_by_owner.status_code == 200
    public, full = seen_by_member.json(), seen_by_owner.json()
    assert public["state"] == full["state"] == "calculated", public["issues"]
    assert all_keys(public).isdisjoint(INTERNAL) and "internal" in full and "cost_snapshot" in full
    assert D(HOURLY) in {D(str(v)).normalize() for v in _numbers(full["cost_snapshot"])}
    assert D(HOURLY) not in {D(str(v)).normalize() for v in _numbers(public)}
    chosen = ask(GREEN, choices={"engagement_kind": "greenfield", "tier": "sprint"})
    assert member.post(offering("green_dev", "/simulate"), json=chosen).status_code == 403
    simulated = owner.post(offering("green_dev", "/simulate"), json=chosen)
    assert simulated.status_code == 200, simulated.text


def _numbers(node):
    if isinstance(node, dict):
        return [n for v in node.values() for n in _numbers(v)]
    if isinstance(node, list):
        return [n for v in node for n in _numbers(v)]
    try:
        return [D(str(node))] if node is not None and not isinstance(node, bool) else []
    except ArithmeticError:
        return []


def fully_priced(client, draft, key):
    """The planning rate, the engineer rate and the capacity block's prices, so selected optional lines can price."""
    config = draft["config"]
    for role in config["roles"]:
        role["bill_rate"] = "150"
    for block in config.get("capacity_blocks", []):
        block.update(included_hours="40", block_price="6000", overage_rate="175")
    saved = client.put(offering(key, "/commercial"), json={"config": config, "expected_revision": draft["revision"]})
    assert saved.status_code == 200, saved.text


def test_ac12_planning_quote_has_no_implementation_price(clients):
    owner, member = clients
    cases = (("greenfield_development", GREEN, {}, ["tm_engineering"], "tm:"),
             ("brownfield_development", BROWN, {"engagement_kind": "brownfield"}, ["ongoing_engineering"], "block:"),
             ("orphan_adoption", BROWN, {"engagement_kind": "brownfield"}, ["ongoing_engineering"], "block:"),
             ("orphan_adoption", BROWN, {"engagement_kind": "audit", "tier": "poc", "billing": "actual_hours"}, [], None))
    for n, (sample, quantities, choices, selected, wanted) in enumerate(cases):
        key = f"ac12_{n}"
        fully_priced(owner, imported(member, sample, key), key)
        extra = {"tm_hours": 10} if sample.startswith("green") else {}
        answer = member.post(offering(key, "/quote-preview"),
                             json=ask({**quantities, **extra}, choices=choices, selected_optional=selected))
        body = answer.json()
        assert answer.status_code == 200 and body["state"] == "calculated", body["issues"]
        keys = [line["key"] for line in body["lines"]]
        assert keys and all(k.startswith(PREFIXES) for k in keys), keys
        if wanted:
            assert any(k.startswith(wanted) for k in keys), keys


def test_ac13_brownfield_without_evidence_is_assessment_first(clients):
    owner, member = clients
    fully_priced(owner, imported(member, "brownfield_development", "brown"), "brown")
    choices = {"engagement_kind": "brownfield"}
    select = ["ongoing_engineering"]
    confirmed = member.post(offering("brown", "/quote-preview"),
                            json=ask({**BROWN, "repos_or_locations": 4}, choices=choices, selected_optional=select)).json()
    assert confirmed["state"] == "calculated", confirmed["issues"]
    assert any(k.startswith("block:") for k in lines(confirmed)), list(lines(confirmed))      # priced once access is confirmed
    answer = member.post(offering("brown", "/quote-preview"),
                         json=ask({**BROWN, "repository_access": 0}, choices=choices, selected_optional=select))
    body = answer.json()
    assert answer.status_code == 200 and body["state"] == "calculated", body["issues"]
    codes = {(i["code"], i["severity"]) for i in body["issues"]}
    assert ("assessment_first", "warning") in codes and ("conditional_scope", "info") in codes
    assert "planning_fee" in lines(body)
    assert not any(k.startswith(("block:", "overage:", "tm:")) for k in lines(body))          # the selected block is dropped
    included = {k for k, v in lines(body).items() if v.get("included_in")}
    assert included == {"planning:intake", "planning:inventory", "planning:inventory_loc"}
    refused = member.post(offering("brown", "/quote-preview"), json=ask(BROWN, choices={"engagement_kind": "greenfield"}))
    assert refused.json()["state"] == "invalid" and "choice_not_allowed" in {i["code"] for i in refused.json()["issues"]}


def test_sample_copies_are_independent(signed_in, monkeypatch):
    monkeypatch.setattr(get_settings(), "offer_templates_enabled", True)
    a_owner, b_owner = signed_in(person("owner")), signed_in(person("owner", GLOBEX))
    for client in (a_owner, b_owner):
        assert client.put(f"{API}/offering-templates/{KEY}/activation", json={"enabled": True}).status_code == 200
        assert client.post(f"{API}/labor-roles", json={"key": "delivery_lead", "name": "d", "hourly_cost": HOURLY}).status_code == 201
    a, b = imported(a_owner, "greenfield_development", "same_key"), imported(b_owner, "greenfield_development", "same_key")
    samples_before = a_owner.get(f"{API}/offering-templates/{KEY}/samples").json()
    config = a["config"]
    config["planning"]["items"][0]["fixed_hours"] = "40"
    config["roles"][0]["bill_rate"] = "300"
    assert a_owner.put(offering("same_key", "/commercial"), json={"config": config, "expected_revision": a["revision"]}).status_code == 200
    assert b_owner.get(offering("same_key", "/commercial")).json()["config"] == b["config"]
    assert b["config"]["planning"]["items"][0]["fixed_hours"] == "4" and b["config"]["roles"][0].get("bill_rate") is None
    assert a_owner.get(f"{API}/offering-templates/{KEY}/samples").json() == samples_before == b_owner.get(f"{API}/offering-templates/{KEY}/samples").json()
    rated(b_owner, b_owner.get(offering("same_key", "/commercial")).json(), "same_key", "150")
    quote_a = a_owner.post(offering("same_key", "/quote-preview"), json=ask(GREEN)).json()
    quote_b = b_owner.post(offering("same_key", "/quote-preview"), json=ask(GREEN)).json()
    assert quote_a["state"] == quote_b["state"] == "calculated", (quote_a["issues"], quote_b["issues"])
    legacy = price_planning_scope(PlanningScopeInputs(engagement_kind="greenfield", functional_areas=12, ux_views=14, external_integrations=4,
                                                      research_items=2, has_ux=True, prototype=True, client_hard_specs=False,
                                                      compliance_or_nfr=True), billing_rate=150)
    fee_b, fee_a = lines(quote_b)["planning_fee"], lines(quote_a)["planning_fee"]
    assert D(str(fee_b["amount"])) == D(str(legacy.fixed_fee)) and D(str(fee_b["quantity"])) == D(int(legacy.billed_hours))
    assert D(str(fee_a["unit_price"])) == 300 and D(str(fee_a["amount"])) != D(str(fee_b["amount"]))


def test_publish_and_version_replay(clients):
    owner, member = clients
    rated(owner, imported(member, "greenfield_development", "pub"), "pub")
    assert member.post(offering("pub", "/versions")).status_code == 403
    published = owner.post(offering("pub", "/versions"))
    assert published.status_code == 201, published.text
    first = member.post(offering("pub", "/quote-preview"), json=ask(GREEN, version=1)).json()
    again = member.post(offering("pub", "/quote-preview"), json=ask(GREEN, version=1)).json()
    assert first["state"] == "calculated" and first["content_hash"] == again["content_hash"] and first["lines"] == again["lines"]
    config = owner.get(offering("pub", "/commercial")).json()
    config["config"]["roles"][0]["bill_rate"] = "999"        # a later edit never changes the published version
    assert owner.put(offering("pub", "/commercial"), json={"config": config["config"], "expected_revision": config["revision"]}).status_code == 200
    replay = member.post(offering("pub", "/quote-preview"), json=ask(GREEN, version=1)).json()
    assert replay["content_hash"] == first["content_hash"] and replay["lines"] == first["lines"]


def test_blueprint_from_sd_offering(clients):
    owner, member = clients
    rated(owner, imported(member, "orphan_adoption", "bp_source"), "bp_source")
    captured = owner.post(f"{API}/offering-blueprints", json={"offering_key": "bp_source", "name": "SD blueprint"})
    assert captured.status_code == 201, captured.text
    blueprint = captured.json()
    expected = T.config_summary(T.parse_config(blueprint["content"]["config"]))
    assert blueprint["summary"]["counts"] == expected and expected["planning_items"] == 16
    assert all(r.get("bill_rate") is None for r in blueprint["content"]["config"]["roles"])
    body = {"blueprint_id": blueprint["id"], "offering_key": "bp_copy", "import_key": "bp-1"}
    assert member.post(f"{API}/offerings/import-sample", json=body).status_code == 201
    copy = member.get(offering("bp_copy", "/commercial")).json()
    assert copy["commercial_template"] == KEY and copy["is_active"] is False
    assert all(r.get("bill_rate") is None for r in copy["config"]["roles"])
    assert copy["config"]["planning"]["items"] == owner.get(offering("bp_source", "/commercial")).json()["config"]["planning"]["items"]


def test_planning_calculator_still_internal_only(signed_in, monkeypatch, db_session):
    with_commercial(db_session, CLIENT_ORG, default_billing_rate=150)      # a client workspace needs a rate to make any offering
    monkeypatch.setattr(get_settings(), "offer_templates_enabled", True)
    client = signed_in(person("owner", CLIENT_ORG))
    refused = client.get(f"{API}/pricing/planning/catalog")
    assert refused.status_code == 403
    assert client.post(f"{API}/pricing/planning/quote", json={"scope": {"engagement_kind": "greenfield"}, "billing_rate": 150}).status_code == 403
    assert client.put(f"{API}/offering-templates/{KEY}/activation", json={"enabled": True}).status_code == 200
    made = client.post(f"{API}/offerings/import-sample",
                       json={"sample_key": "greenfield_development", "offering_key": "client_sd", "import_key": "c-1"})
    assert made.status_code == 201, made.text
