import itertools
import json

import pytest

from app.core.config import get_settings
from app.models import Campaign
from tests.offer_template_api import ASK, PRICED, clients, make_templated, offer_templates_on  # noqa: F401
from tests.offer_template_fixtures import stub_template  # noqa: F401
from tests.settings_fixtures import ACME, GLOBEX, http, signed_in  # noqa: F401
from tests.test_auth_routes import _api_operations

READS = ["/offering-templates", "/offering-templates/stub", "/offering-templates/stub/samples", "/offerings/one/versions",
         "/offerings/one/versions/1", "/offerings/one/discovery-schema", "/labor-roles", "/labor-roles/{role}",
         "/catalog/items/{item}/cost-versions", "/offering-blueprints", "/offering-blueprints/{blueprint}"]
MEMBER_WRITES = [("POST", "/offerings/import-sample", {"sample_key": "stub_basic", "offering_key": "m_{n}", "import_key": "m-{n}", "dry_run": True}),
                 ("POST", "/offerings/one/clone", {"offering_key": "c_{n}", "name": "C"}),
                 ("PUT", "/offerings/one/commercial", {"config": PRICED, "expected_revision": "{revision}"}),
                 ("POST", "/offerings/one/commercial/validate", None), ("POST", "/offerings/one/quote-preview", ASK)]
OWNER_WRITES = [("PUT", "/offering-templates/stub/activation", {"enabled": True}), ("POST", "/offerings/one/versions", None),
                ("POST", "/catalog/items/{item}/cost-versions", {"unit_cost": "1", "effective_from": "2026-02-01"}),
                ("POST", "/labor-roles", {"key": "r_{n}", "name": "R"}), ("PATCH", "/labor-roles/{role}", {"name": "N"}),
                ("POST", "/offerings/plain/commercial", {"commercial_template": "stub"}),
                ("POST", "/offering-blueprints", {"offering_key": "one", "name": "B {n}"}),
                ("PATCH", "/offering-blueprints/{blueprint}", {"industry": "Legal"}),
                ("POST", "/offerings/one/archive", None)]                      # archive last: it ends the offering
NEW_OPERATIONS = {("GET", "/api/v1/offering-templates"), ("GET", "/api/v1/offering-templates/{commercial_template}"),
    ("PUT", "/api/v1/offering-templates/{commercial_template}/activation"), ("GET", "/api/v1/offering-templates/{commercial_template}/samples"),
    ("POST", "/api/v1/offerings/import-sample"), ("POST", "/api/v1/offerings/{key}/clone"), ("GET", "/api/v1/offerings/{key}/commercial"),
    ("PUT", "/api/v1/offerings/{key}/commercial"), ("POST", "/api/v1/offerings/{key}/commercial"),
    ("POST", "/api/v1/offerings/{key}/commercial/validate"),
    ("GET", "/api/v1/offerings/{key}/versions"), ("GET", "/api/v1/offerings/{key}/versions/{number}"), ("POST", "/api/v1/offerings/{key}/versions"),
    ("POST", "/api/v1/offerings/{key}/archive"), ("GET", "/api/v1/offerings/{key}/discovery-schema"),
    ("POST", "/api/v1/offerings/{key}/quote-preview"), ("POST", "/api/v1/offerings/{key}/simulate"),
    ("GET", "/api/v1/catalog/items/{item_id}/cost-versions"), ("POST", "/api/v1/catalog/items/{item_id}/cost-versions"),
    ("GET", "/api/v1/labor-roles"), ("POST", "/api/v1/labor-roles"), ("GET", "/api/v1/labor-roles/{role_id}"), ("PATCH", "/api/v1/labor-roles/{role_id}"),
    ("GET", "/api/v1/offering-blueprints"), ("POST", "/api/v1/offering-blueprints"),
    ("GET", "/api/v1/offering-blueprints/{blueprint_id}"), ("PATCH", "/api/v1/offering-blueprints/{blueprint_id}")}

@pytest.fixture
def world(signed_in, db_session, stub_template, offer_templates_on):
    """ACME with a catalog item, a labor role and the offering "one" published as version 1; GLOBEX with the template enabled."""
    acme, globex = clients(signed_in), clients(signed_in, GLOBEX)
    item = acme.owner.post("/api/v1/catalog/items", json={"name": "RMM", "kind": "recurring_service", "billing": "monthly", "unit_price": 0}).json()["id"]
    role = acme.owner.post("/api/v1/labor-roles", json={"key": "l1", "name": "L1"}).json()["id"]
    make_templated(db_session, "one", organization_id=ACME, config=PRICED)
    db_session.add(Campaign(kind="offering", offering_key="plain", name="Plain", is_active=False, organization_id=ACME))
    db_session.commit()                                                        # an offering with no pricing model yet
    assert acme.owner.post("/api/v1/offerings/one/versions").status_code == 201
    assert globex.owner.put("/api/v1/offering-templates/stub/activation", json={"enabled": True}).status_code == 200
    blueprint = acme.owner.post("/api/v1/offering-blueprints", json={"offering_key": "one", "name": "Saved"}).json()["id"]
    acme.globex, acme.ids, acme.counter = globex, {"{item}": item, "{role}": role, "{blueprint}": blueprint}, itertools.count()
    return acme

def fill(world, path: str) -> str:
    for name, value in world.ids.items():
        path = path.replace(name, value)
    return "/api/v1" + path

def call(world, client, row):
    """Send one table row: a fresh {n} in the body and the live revision for "{revision}"."""
    method, path, body = row
    if body is not None:
        revision = world.owner.get("/api/v1/offerings/one/commercial").json()["revision"]
        text = json.dumps(body).replace("{n}", str(next(world.counter))).replace('"{revision}"', str(revision))
        body = json.loads(text)
    return client.request(method, fill(world, path), json=body)

def test_the_route_guard_covers_exactly_these_operations():
    assert len(NEW_OPERATIONS) == 27 and NEW_OPERATIONS <= _api_operations()
    assert {o for o in _api_operations() if "offering-templates" in o[1] or "labor-roles" in o[1] or "cost-versions" in o[1]
            or "offering-blueprints" in o[1]} <= NEW_OPERATIONS

def test_roles_on_every_route_class(world):
    everyone = (world.viewer, world.member, world.owner, world.key)
    for path in READS:
        assert [c.get(fill(world, path)).status_code for c in everyone] == [200] * 4, path
    assert [c.get("/api/v1/offerings/one/commercial").status_code for c in everyone] == [403, 200, 200, 200]
    for row in MEMBER_WRITES + OWNER_WRITES:
        assert call(world, world.viewer, row).json()["code"] == "insufficient_role", row
    for client in (world.member, world.key):
        assert all(call(world, client, row).status_code in (200, 201) for row in MEMBER_WRITES)
        assert all(call(world, client, row).json()["code"] == "insufficient_role" for row in OWNER_WRITES)
    assert all(call(world, world.owner, row).status_code in (200, 201) for row in MEMBER_WRITES + OWNER_WRITES)

def test_another_organization_gets_404_everywhere(world):        # AC-16
    theirs = world.globex.owner
    assert theirs.get("/api/v1/labor-roles").json() == [] and theirs.get("/api/v1/offering-templates/stub").json()["enabled"] is True
    for path in ("/offerings/one/commercial", "/offerings/one/versions", "/offerings/one/versions/1", "/offerings/one/discovery-schema",
                 "/labor-roles/{role}", "/catalog/items/{item}/cost-versions", "/offering-blueprints/{blueprint}"):
        assert theirs.get(fill(world, path)).status_code == 404, path
    for row in MEMBER_WRITES[1:] + OWNER_WRITES[1:3] + OWNER_WRITES[4:] + [("POST", "/offerings/one/simulate", ASK)]:
        assert call(world, theirs, row).status_code == 404, row
    assert world.owner.get("/api/v1/offerings/one/commercial").json()["revision"] == 1      # nothing of ACME's moved

def test_everything_is_404_while_the_setting_is_off(http, stub_template):
    for method, path in sorted(NEW_OPERATIONS):
        answer = http.request(method, path.replace("{", "").replace("}", ""))
        assert answer.status_code == 404 and answer.json()["code"] == "offer_templates_disabled", (method, path)
    assert http.get("/api/v1/offerings").status_code == 200

def test_turning_the_setting_off_leaves_templated_offerings_to_the_legacy_routes(world, monkeypatch):   # AC-18
    draft = {"sample_key": "stub_basic", "offering_key": "kept_draft", "import_key": "off-1"}
    assert world.member.post("/api/v1/offerings/import-sample", json=draft).status_code == 201
    monkeypatch.setattr(get_settings(), "offer_templates_enabled", False)
    owner = world.owner
    listed = owner.get("/api/v1/offerings")
    assert listed.status_code == 200 and [o["profile"]["key"] for o in listed.json()] == ["one"]         # the published one, as any offering
    assert {o["profile"]["key"] for o in owner.get("/api/v1/offerings?include_inactive=true").json()} == {"one", "kept_draft", "plain"}
    assert owner.get("/api/v1/offerings/one").json()["is_active"] is True and owner.get("/api/v1/offerings/kept_draft").json()["is_active"] is False
    renamed = owner.patch("/api/v1/offerings/kept_draft", json={"name": "Renamed", "is_active": False, "profile": {"key": "kept_draft"}})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Renamed"
    campaigns = {c["offering_key"]: c for c in owner.get("/api/v1/campaigns").json()}
    assert (campaigns["one"]["is_active"], campaigns["kept_draft"]["is_active"]) == (True, False)
    for refused in (owner.patch("/api/v1/offerings/kept_draft", json={"is_active": True}),               # the guards do not depend on the setting
                    owner.patch(f"/api/v1/campaigns/{campaigns['kept_draft']['id']}", json={"is_active": True})):
        assert refused.status_code == 409 and refused.json()["code"] == "offering_not_published"
    assert owner.delete(f"/api/v1/campaigns/{campaigns['one']['id']}").json()["code"] == "offering_has_commercial"
    for path in ("/offering-templates", "/offerings/one/commercial", "/offerings/one/versions", "/offerings/kept_draft/commercial"):
        off = owner.get("/api/v1" + path)
        assert off.status_code == 404 and off.json()["code"] == "offer_templates_disabled", path
