"""Offering blueprints over HTTP (Plan 2, B5): capture, the reads, the owner writes, sharing, and what is never returned."""
import hashlib
import json
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlmodel import select

from app.models import Campaign, OfferingBlueprint, OfferingCommercial
from app.offer_templates.contracts import sample_item_placeholder
from tests.offer_template_api import clients, make_templated, offer_templates_on  # noqa: F401
from tests.offer_template_fixtures import stub_template  # noqa: F401
from tests.settings_fixtures import ACME, CLIENT_ORG, GLOBEX, http, key, signed_in  # noqa: F401

B = "/api/v1/offering-blueprints"
# Every number ACME entered: the offer's price, the item's price and cost, and its cost version. None may be read back.
PRICE, ITEM_PRICE, ITEM_COST, COST_VERSION = "555.55", "777.77", "333.33", "444.4444"
NEVER = ("source_item_id", PRICE, ITEM_PRICE, ITEM_COST, COST_VERSION, "unit_cost", "supplier")
ROW_KEYS = {"id", "name", "description", "industry", "commercial_template", "template_version", "shared", "mine", "status",
            "summary", "created_at", "updated_at"}


@pytest.fixture
def world(signed_in, db_session, stub_template, offer_templates_on):
    """ACME (internal) with a priced catalog item and the priced offering "one": version 1 published, then edited. GLOBEX
    (internal) and CLIENT_ORG (a client) each have the template on and nothing else."""
    acme, globex, client = clients(signed_in), clients(signed_in, GLOBEX), clients(signed_in, CLIENT_ORG)
    item = acme.owner.post("/api/v1/catalog/items", json={"name": "RMM agent", "sku": "RMM-1", "kind": "recurring_service", "billing": "monthly",
                                                           "unit_price": float(ITEM_PRICE), "unit_cost": float(ITEM_COST)}).json()["id"]
    assert acme.owner.post(f"/api/v1/catalog/items/{item}/cost-versions",
                           json={"unit_cost": COST_VERSION, "effective_from": "2026-01-01"}).status_code == 201
    config = {"commercial_template": "stub", "unit_price": PRICE, "catalog_item_id": item, "role_key": "l1"}
    make_templated(db_session, "one", organization_id=ACME, config=config)
    campaign = db_session.exec(select(Campaign).where(Campaign.offering_key == "one")).one()
    campaign.name, campaign.description = "Managed desk", "Desk support"
    campaign.default_deliverables_json, campaign.default_exclusions_json = '["Help desk"]', '["Hardware"]'
    db_session.add(campaign); db_session.commit()
    assert acme.owner.post("/api/v1/offerings/one/versions").status_code == 201
    assert acme.owner.put("/api/v1/offerings/one/commercial", json={"config": {**config, "role_key": "l2"}, "expected_revision": 1}).status_code == 200
    for other in (globex, client):
        assert other.owner.put("/api/v1/offering-templates/stub/activation", json={"enabled": True}).status_code == 200
    return SimpleNamespace(acme=acme, globex=globex, client=client, item=item, owner_key=signed_in(key("owner", ACME)))


def capture(client, **over):
    return client.post(B, json={"offering_key": "one", "name": "Desk template", **over})


def test_capture_stores_the_structure_and_no_number(world, db_session):
    answer = capture(world.acme.owner, description="For desks", industry="Legal")
    body = answer.json()
    assert answer.status_code == 201 and set(body) == ROW_KEYS | {"content"}
    placeholder = str(sample_item_placeholder(f"blueprint:{body['id']}", "rmm_1"))
    assert body["content"] == {
        "offering": {"name": "Managed desk", "description": "Desk support", "deliverables": ["Help desk"], "exclusions": ["Hardware"]},
        "catalog": [{"sample_item_key": "rmm_1", "name": "RMM agent", "kind": "recurring_service", "unit": "each", "billing": "monthly",
                     "sku": "RMM-1"}],
        "config": {"commercial_template": "stub", "currency": "USD", "unit_price": None, "catalog_item_id": placeholder, "role_key": "l2"}}
    assert (body["name"], body["description"], body["industry"], body["shared"], body["mine"], body["status"]) == (
        "Desk template", "For desks", "Legal", False, True, "active")
    assert (body["commercial_template"], body["template_version"]) == ("stub", "1")
    assert body["summary"] == {"drivers": 0, "components": 0, "activities": 0, "catalog": 1, "counts": {}}
    row = db_session.exec(select(OfferingBlueprint)).one()
    stored = json.loads(row.content_json)
    assert stored["catalog"][0]["source_item_id"] == world.item and {k: v for k, v in stored["catalog"][0].items() if k != "source_item_id"} == body["content"]["catalog"][0]
    assert (row.organization_id, row.source_offering_key, row.created_by is not None) == (ACME, "one", True)
    assert row.content_hash == hashlib.sha256(row.content_json.encode()).hexdigest()
    assert all(secret not in row.content_json for secret in NEVER[1:])            # nothing priced is even stored
    published = capture(world.acme.owner, name="From version 1", version=1).json()
    assert published["content"]["config"]["role_key"] == "l1"                       # the version's content, not the working copy
    listed = world.acme.viewer.get(B).json()
    assert [set(row) for row in listed] == [ROW_KEYS, ROW_KEYS] and {row["name"] for row in listed} == {"Desk template", "From version 1"}
    assert world.acme.viewer.get(f"{B}?commercial_template=other").json() == []
    assert world.acme.viewer.get(f"{B}/{body['id']}").json() == body


def test_roles_on_every_route(world):
    acme = world.acme
    blueprint = capture(acme.owner).json()["id"]
    everyone = (acme.viewer, acme.member, acme.owner, acme.key)
    assert [c.get(B).status_code for c in everyone] == [200] * 4 and [c.get(f"{B}/{blueprint}").status_code for c in everyone] == [200] * 4
    for client in (acme.viewer, acme.member, acme.key):
        assert capture(client).json()["code"] == "insufficient_role" and capture(client).status_code == 403
        assert client.patch(f"{B}/{blueprint}", json={"name": "N"}).json()["code"] == "insufficient_role"
    owner_key = world.owner_key                                 # a machine key is never an owner, whatever role it carries
    assert capture(owner_key).json()["code"] == "machine_key_read_only"
    assert owner_key.patch(f"{B}/{blueprint}", json={"shared": True}).json()["code"] == "machine_key_read_only"
    patched = acme.owner.patch(f"{B}/{blueprint}", json={"name": "Renamed", "description": "D", "industry": "Dental"})
    assert patched.status_code == 200 and set(patched.json()) == ROW_KEYS
    assert (patched.json()["name"], patched.json()["description"], patched.json()["industry"]) == ("Renamed", "D", "Dental")
    assert len(acme.owner.get(B).json()) == 1                   # the refused captures wrote nothing


def test_private_until_shared_and_never_writable_elsewhere(world):
    acme, globex = world.acme, world.globex
    blueprint = capture(acme.owner).json()["id"]
    one = f"{B}/{blueprint}"
    assert globex.owner.get(B).json() == [] and globex.owner.get(one).json()["code"] == "blueprint_not_found"
    assert globex.owner.patch(one, json={"name": "Mine now"}).status_code == 404
    assert acme.owner.patch(one, json={"shared": True}).json()["shared"] is True
    for reader in (globex.viewer, globex.member, globex.owner, globex.key):
        (row,) = reader.get(B).json()
        assert (row["id"], row["mine"], row["shared"]) == (blueprint, False, True) and reader.get(one).status_code == 200
    for change in ({"shared": False}, {"shared": True}, {"status": "archived"}, {"name": "Taken"}, {"description": "x"}, {"industry": "x"}):
        refused = globex.owner.patch(one, json=change)
        assert refused.status_code == 404 and refused.json()["code"] == "blueprint_not_found", change
    mine = acme.owner.get(one).json()
    assert (mine["shared"], mine["status"], mine["name"], mine["mine"]) == (True, "active", "Desk template", True)
    assert acme.owner.patch(one, json={"shared": False}).status_code == 200            # unshared: gone elsewhere
    assert globex.owner.get(B).json() == [] and globex.owner.get(one).status_code == 404
    assert acme.owner.patch(one, json={"shared": True, "status": "archived"}).status_code == 200   # archived: gone elsewhere
    assert globex.owner.get(B).json() == [] and globex.owner.get(f"{B}?include_archived=true").json() == []
    assert globex.owner.get(one).status_code == 404
    assert acme.viewer.get(B).json() == [] and [row["status"] for row in acme.viewer.get(f"{B}?include_archived=true").json()] == ["archived"]
    assert acme.viewer.get(one).json()["status"] == "archived"                           # archive never deletes
    assert acme.owner.patch(one, json={"status": "active"}).json()["status"] == "active"
    assert [row["id"] for row in globex.owner.get(B).json()] == [blueprint]


def test_only_an_internal_workspace_shares(world, db_session):
    make_templated(db_session, "theirs", organization_id=CLIENT_ORG)
    blueprint = world.client.owner.post(B, json={"offering_key": "theirs", "name": "Client template"}).json()["id"]
    refused = world.client.owner.patch(f"{B}/{blueprint}", json={"shared": True, "name": "Not applied"})
    assert refused.status_code == 403 and refused.json()["code"] == "internal_workspace_required"
    kept = world.client.owner.get(f"{B}/{blueprint}").json()
    assert (kept["shared"], kept["name"]) == (False, "Client template") and world.acme.owner.get(B).json() == []
    assert world.client.owner.patch(f"{B}/{blueprint}", json={"shared": False, "industry": "Retail"}).status_code == 200


def test_with_sign_in_off_anyone_captures_and_shares(http, db_session, stub_template, offer_templates_on):
    make_templated(db_session, "local")
    local = http.post(B, json={"offering_key": "local", "name": "Local"}).json()
    assert local["mine"] is True and http.patch(f"{B}/{local['id']}", json={"shared": True}).json()["shared"] is True
    assert [row["id"] for row in http.get(B).json()] == [local["id"]]


def test_no_read_by_anyone_returns_a_source_id_a_price_or_a_cost(world):
    acme, globex = world.acme, world.globex
    created = capture(acme.owner)
    one = f"{B}/{created.json()['id']}"
    shared = acme.owner.patch(one, json={"shared": True})
    answers = [created, shared, capture(acme.owner, name="V1", version=1)]
    for reader in (acme.viewer, acme.member, acme.owner, acme.key, globex.viewer, globex.member, globex.owner, globex.key):
        answers += [reader.get(B), reader.get(f"{B}?include_archived=true"), reader.get(one)]
    assert all(answer.status_code in (200, 201) for answer in answers)
    for answer in answers:
        assert [word for word in NEVER + (world.item,) if word in answer.text] == [], answer.request.url
    assert "catalog_item_id" in globex.viewer.get(one).text and "RMM-1" in globex.viewer.get(one).text    # the structure is there


def test_limits_and_refusals(world, db_session):
    owner = world.acme.owner
    for bad in ({"name": ""}, {"name": "n" * 201}, {"description": "d" * 2001}, {"industry": "i" * 81}, {"version": 0}, {"extra": 1}):
        assert capture(owner, **bad).status_code == 422, bad
    assert capture(owner, name="n" * 200, description="d" * 2000, industry="i" * 80).status_code == 201
    assert capture(owner, offering_key="nope").json()["code"] == "offering_not_found"
    assert capture(owner, version=9).json()["code"] == "version_not_found"
    db_session.add(Campaign(kind="offering", offering_key="plain", name="Plain", is_active=False, organization_id=ACME)); db_session.commit()
    assert capture(owner, offering_key="plain").json()["code"] == "offering_not_templated"
    blueprint = capture(owner).json()["id"]
    for bad in ({"name": None}, {"name": ""}, {"shared": None}, {"status": "deleted"}, {"status": None}, {"description": None},
                {"industry": "i" * 81}, {"content": {}}):
        assert owner.patch(f"{B}/{blueprint}", json=bad).status_code == 422, bad
    assert owner.patch(f"{B}/{uuid4()}", json={"name": "N"}).json()["code"] == "blueprint_not_found"
    assert owner.get(f"{B}/{uuid4()}").json()["code"] == "blueprint_not_found"
    assert owner.request("DELETE", f"{B}/{blueprint}").status_code == 405                 # there is no delete
    assert owner.post("/api/v1/offerings/one/archive").status_code == 200                 # an archived offering can be captured
    assert capture(owner, name="After archive").status_code == 201
    commercial = db_session.exec(select(OfferingCommercial)).first()
    commercial.config_json = '{"commercial_template": "stub", "unit_price": "not a number"}'
    db_session.add(commercial); db_session.commit()
    broken = capture(owner, name="Broken")
    assert broken.status_code == 409 and broken.json()["code"] == "stored_config_invalid"


def test_a_referenced_item_that_is_gone_is_dropped(world, db_session):
    gone = str(uuid4())
    make_templated(db_session, "two", organization_id=ACME, config={"commercial_template": "stub", "unit_price": PRICE, "catalog_item_id": gone})
    content = capture(world.acme.owner, offering_key="two").json()["content"]
    assert content["catalog"] == [] and content["config"]["catalog_item_id"] is None and gone not in json.dumps(content)


def test_managed_services_capture_counts_and_drops_missing_items_to_no_cost(db_session, offer_templates_on):
    from app.models.quote import CatalogItem
    from app.offer_templates.managed_services.template import ManagedServicesTemplate
    from app.services.offer_templates import blueprints
    template = ManagedServicesTemplate()
    sample = max(template.samples(), key=lambda s: sum(c["cost"]["kind"] == "catalog" for c in s.config["components"]))
    costs = [c["cost"] for c in sample.config["components"] if c["cost"]["kind"] == "catalog"]
    kept = costs[0]["catalog_item_id"]                                          # one referenced item exists, the others are gone
    db_session.add(CatalogItem(id=UUID(kept), name="Kept item", kind="recurring_service", billing="monthly", unit_price=Decimal("12"),
                               unit_cost=Decimal("7")))
    make_templated(db_session, "ms", config=sample.config, commercial_template=template.key, template_version=template.version)
    row = blueprints.capture(db_session, offering_key="ms", name="MS", description="", industry="IT", version=None, actor=None)
    read = blueprints.detail(db_session, row)
    config = read.content.config
    after = [c["cost"] for c in config["components"] if c["cost"]["kind"] != "fixed" and c["cost"]["kind"] != "pooled"]
    placeholder = str(sample_item_placeholder(f"blueprint:{row.id}", "kept_item"))
    assert [c for c in after if c["kind"] == "catalog"] == [{"kind": "catalog", "catalog_item_id": placeholder}]
    assert len(costs) > 1 and sum(c["kind"] == "none" for c in after) >= len(costs) - 1
    assert [e.sample_item_key for e in read.content.catalog] == ["kept_item"] and template.parse_config(config) is not None
    assert read.summary.model_dump() == {"drivers": len(config["drivers"]), "components": len(config["components"]),
                                         "activities": len(config["activities"]), "catalog": 1,
                                         "counts": {"drivers": len(config["drivers"]), "components": len(config["components"]),
                                                    "activities": len(config["activities"])}}
    assert read.summary.drivers > 0 and read.summary.components > 0 and kept not in read.model_dump_json()


def test_the_setting_off_is_404(http, stub_template):
    for method, path in (("GET", B), ("GET", f"{B}/{uuid4()}"), ("POST", B), ("PATCH", f"{B}/{uuid4()}")):
        answer = http.request(method, path, json={})
        assert answer.status_code == 404 and answer.json()["code"] == "offer_templates_disabled", (method, path)
