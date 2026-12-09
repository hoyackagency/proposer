"""Managed Services through Part A2's routes."""
import copy
import json
from decimal import Decimal as D

import pytest

from app.core.config import get_settings
from tests import managed_services_fixtures as fx
from tests.quote_fixtures import all_keys
from tests.settings_fixtures import http, person, signed_in  # noqa: F401  (http and signed_in are fixtures)

API = "/api/v1"
JSON = {"content-type": "application/json"}
INTERNAL = {"cost", "margin", "internal", "cost_snapshot", "hourly_cost", "unit_cost"}
QUANTITIES = {"users": "50", "workstations": "65", "servers": "3", "network_devices": "8", "sites": "2"}
ASK = {"quantities": {k: {"value": v, "source": "confirmed"} for k, v in QUANTITIES.items()},
       "mode": "firm", "as_of": "2026-12-01", "version": 1}


HOURLY, UNIT_COST = "83.25", "47.13"                                     # distinctive: no quantity or price shares them


def offering(key, tail=""):
    return f"{API}/offerings/{key}{tail}"


def leaves(node):
    """Every scalar in a JSON body, as a Decimal where it is a number."""
    if isinstance(node, dict):
        return [v for value in node.values() for v in leaves(value)]
    if isinstance(node, list):
        return [v for value in node for v in leaves(value)]
    try:
        return [D(str(node)).normalize()] if not isinstance(node, bool) and node is not None else []
    except ArithmeticError:
        return [node]


def internal_figures(full):
    """The cost and margin figures of an internal quote body. Zero and one are left out: a line without a cost has margin
    one, and quantities of zero and one are everywhere in a quote."""
    hidden = [full["internal"], full["cost_snapshot"], [l.get(k) for l in full["lines"] for k in ("cost", "margin")],
              [l.get(k) for l in full["workload"]["lines"] for k in ("hourly_cost", "cost")]]
    return {v for v in leaves(hidden) if isinstance(v, D)} - {D(0), D(1)}


def errors(body):
    return {(i["code"], i["path"]) for i in body["issues"] if i["severity"] == "error"}


@pytest.fixture
def clients(signed_in, monkeypatch):
    monkeypatch.setattr(get_settings(), "offer_templates_enabled", True)
    owner, member = signed_in(person("owner")), signed_in(person("member"))
    assert owner.put(f"{API}/offering-templates/managed_services/activation", json={"enabled": True}).status_code == 200
    return owner, member


def imported(member, sample, key) -> dict:
    body = {"sample_key": sample, "offering_key": key, "import_key": f"e2e-{key}"}
    assert member.post(f"{API}/offerings/import-sample", json=body).status_code == 201
    return member.get(offering(key, "/commercial")).json()


def filled(owner, member, key, draft) -> dict:
    """Create the roles and cost versions the draft needs, save it with every number filled, and return that config."""
    config = fx.fill_numbers(draft["config"])
    for role_key in sorted({a["role_key"] for a in config["activities"]}):
        assert owner.post(f"{API}/labor-roles", json={"key": role_key, "name": role_key, "hourly_cost": HOURLY}).status_code == 201
    for component in config["components"]:
        if component.get("cost", {}).get("kind") == "catalog":
            versions = f"{API}/catalog/items/{component['cost']['catalog_item_id']}/cost-versions"
            assert owner.post(versions, json={"unit_cost": UNIT_COST, "currency": "USD", "effective_from": "2026-01-01"}).status_code == 201
    saved = member.put(offering(key, "/commercial"), json={"config": config, "expected_revision": draft["revision"]})
    assert saved.status_code == 200
    return config


@pytest.mark.filterwarnings("error:Pydantic serializer warnings")      # a stored config serializes without a type surprise
def test_ac01_import_fill_publish_preview_and_simulate(clients):
    owner, member = clients
    drafts = {key: imported(member, key, key) for key in ("managed_it", "managed_devops")}
    clone = {"offering_key": "managed_it_custom", "name": "Custom managed IT"}
    assert member.post(offering("managed_it", "/clone"), json=clone).status_code == 201
    drafts["managed_it_custom"] = member.get(offering("managed_it_custom", "/commercial")).json()
    assert {d["commercial_template"] for d in drafts.values()} == {"managed_services"}
    assert {d["status"] for d in drafts.values()} == {"draft"}

    url, revision = offering("managed_it", "/commercial"), drafts["managed_it"]["revision"]
    for bad in ("NaN", "1e400", '"NaN"', '"1e400"', '" 12 "', "0.30000000000000004"):   # raw JSON values; the first two
        broken = copy.deepcopy(drafts["managed_it"]["config"])                # reach Python as floats that are not finite
        broken.setdefault("policies", {})["margin_floor"] = "@bad@"
        body = json.dumps({"config": broken, "expected_revision": revision}).replace('"@bad@"', bad)
        refused = member.put(url, content=body, headers=JSON)                  # refused, not stored, never a 500
        assert refused.status_code == 422 and refused.json()["code"] == "invalid_config"
        assert "margin_floor" in refused.json()["detail"]
    assert member.get(url).json()["revision"] == revision

    filled(owner, member, "managed_it", drafts["managed_it"])
    for other in ("managed_devops", "managed_it_custom"):                  # independent configurations
        assert member.get(offering(other, "/commercial")).json()["config"] == drafts[other]["config"]
    checked = member.post(url + "/validate").json()
    assert checked["ok"] is True and errors(checked) == set()

    versions = offering("managed_it", "/versions")
    assert member.post(versions).status_code == 403 and owner.post(versions).status_code == 201
    preview = offering("managed_it", "/quote-preview")
    seen_by_member, seen_by_owner = member.post(preview, json=ASK), owner.post(preview, json=ASK)
    assert seen_by_member.status_code == seen_by_owner.status_code == 200
    public, full = seen_by_member.json(), seen_by_owner.json()
    assert all_keys(public).isdisjoint(INTERNAL) and "internal" in full and "cost_snapshot" in full
    figures = internal_figures(full)                                       # values, not only keys: no cost reaches a member
    assert {D(HOURLY), D(UNIT_COST)} <= figures and figures.isdisjoint(leaves(public)), figures & set(leaves(public))
    assert D(str(public["totals"]["recurring_monthly"])) == D(str(full["totals"]["recurring_monthly"])) == D("6700")
    extra = next(l for l in public["lines"] if l["key"] == "extra_endpoints")
    assert D(str(extra["quantity"])) == 15 and D(str(extra["amount"])) == D("1500")
    assert full["state"] == "calculated" and full["content_hash"] == owner.post(preview, json=ASK).json()["content_hash"]

    boundary = (({"discount_percent": "100"}, ("discount_out_of_range", "discount_percent")),
                ({"discount_percent": "-1"}, ("discount_out_of_range", "discount_percent")),
                ({"term_months": 0}, ("term_invalid", "term_months")),
                ({"term_months": 601}, ("term_invalid", "term_months")))
    for bad, expected in boundary:                                         # 200, an invalid state, no price, one exact error
        answer = owner.post(preview, json={**ASK, **bad})
        assert answer.status_code == 200, bad
        assert answer.json()["state"] == "invalid" and answer.json()["lines"] == [], bad
        assert errors(answer.json()) == {expected}, bad
    refused = owner.post(preview, json={**ASK, "as_of": "2099-01-01"})    # the service has the clock (record 9.11)
    assert refused.status_code == 422 and refused.json()["code"] == "as_of_in_future"

    scenario = {**ASK, "scenarios": [{"name": "double labor", "labor_hours_multiplier": "2"}]}
    assert member.post(offering("managed_it", "/simulate"), json=scenario).status_code == 403
    simulated = owner.post(offering("managed_it", "/simulate"), json=scenario)
    assert simulated.status_code == 200 and simulated.json()["risk"]["scenarios"][0]["name"] == "double labor"


def test_ac17_an_invalid_configuration_is_stored_reported_and_cannot_be_published(clients):
    owner, member = clients
    draft = imported(member, "managed_it", "managed_it")
    config = filled(owner, member, "managed_it", draft)
    by_key = {c["key"]: c for c in config["components"]}
    by_key["rmm"]["depends_on"], by_key["antivirus"]["depends_on"] = ["antivirus"], ["rmm"]     # a rule cycle
    by_key["patching"]["quantity"]["multiplier"] = "-1"                                          # a negative quantity
    by_key["voip"]["price"]["margin"] = "1"                                                      # a margin of 100%
    url = offering("managed_it", "/commercial")
    assert member.put(url, json={"config": config, "expected_revision": draft["revision"] + 1}).status_code == 200
    checked = member.post(url + "/validate")
    assert checked.status_code == 200 and checked.json()["ok"] is False
    assert {"dependency_cycle", "negative_quantity", "margin_out_of_range"} <= {code for code, _ in errors(checked.json())}
    refused = owner.post(offering("managed_it", "/versions"))
    assert refused.status_code == 422 and refused.json()["code"] == "offering_invalid" and "components/" in refused.json()["detail"]


def test_a_catalog_item_deleted_after_publishing_is_a_missing_cost_not_a_500(clients):
    owner, member = clients
    config = filled(owner, member, "managed_it", imported(member, "managed_it", "managed_it"))
    assert owner.post(offering("managed_it", "/versions")).status_code == 201
    index, rmm = next((i, c) for i, c in enumerate(config["components"]) if c["key"] == "rmm")
    assert owner.delete(f"{API}/catalog/items/{rmm['cost']['catalog_item_id']}").status_code == 204
    missing = ("cost_missing", f"components/{index}/cost")
    checked = member.post(offering("managed_it", "/commercial/validate"))
    assert checked.status_code == 200 and missing in errors(checked.json())
    after = owner.post(offering("managed_it", "/quote-preview"), json=ASK)
    assert after.status_code == 200 and after.json()["state"] == "invalid" and after.json()["lines"] == []
    assert missing in errors(after.json())
    kept = owner.get(offering("managed_it", "/versions/1"))
    assert kept.status_code == 200 and kept.json()["number"] == 1


def test_an_oversized_draft_is_refused_without_resolving_a_cost(clients, monkeypatch):
    from uuid import uuid4

    from app.services.offer_templates import costs, lifecycle, quoting
    resolved: list[int] = []

    def counted(session, refs, as_of, stale_days, *margin_defaults):
        resolved.append(len(refs))
        return costs.resolve_costs(session, refs, as_of, stale_days, *margin_defaults)

    monkeypatch.setattr(lifecycle, "resolve_costs", counted)
    monkeypatch.setattr(quoting, "resolve_costs", counted)
    _owner, member = clients
    draft = imported(member, "managed_it", "managed_it")
    probe = {"name": "p", "category": "custom", "quantity": {"kind": "fixed", "quantity": "1"},
             "price": {"kind": "fixed_rate", "unit_price": "1"}}
    many = {**draft["config"], "components": [{**probe, "key": f"c{n}", "cost": {"kind": "catalog", "catalog_item_id": str(uuid4())}}
                                              for n in range(501)], "activities": []}
    busy = {**draft["config"], "activities": [{"key": f"a{n}", "name": "a", "category": "reactive", "role_key": f"r{n}",
                                               "method": {"kind": "fixed_hours", "hours": "1"}} for n in range(2001)]}
    url, revision = offering("managed_it", "/commercial"), draft["revision"]
    for config, expected in ((many, ("too_many_components", "components")), (busy, ("too_many_activities", "activities"))):
        assert member.put(url, json={"config": config, "expected_revision": revision}).status_code == 200
        revision += 1
        checked = member.post(url + "/validate")
        quoted = member.post(offering("managed_it", "/quote-preview"), json={**ASK, "version": None})
        assert checked.status_code == quoted.status_code == 200
        assert errors(checked.json()) == errors(quoted.json()) == {expected} and quoted.json()["lines"] == []
    assert resolved == [0, 0, 0, 0]
