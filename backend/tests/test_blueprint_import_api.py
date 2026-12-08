"""Importing an offering from a blueprint (Plan 2, B6): the sample import, fed from a saved blueprint."""
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlmodel import select

from app.models import OfferingBlueprint, OfferingCommercial
from app.models.quote import CatalogItem
from app.schemas.offer_template import SampleImportRequest
from tests.offer_template_api import offer_templates_on  # noqa: F401
from tests.offer_template_fixtures import stub_template  # noqa: F401
from tests.settings_fixtures import ACME, GLOBEX, http, signed_in  # noqa: F401
from tests.test_offering_blueprints_api import B, NEVER, capture, world  # noqa: F401

I = "/api/v1/offerings/import-sample"


def body(blueprint: str, **over) -> dict:
    return {"blueprint_id": blueprint, "offering_key": "from_blueprint", "import_key": "bp-1", **over}


@pytest.fixture
def shared(world):
    """ACME's blueprint of the offering "one", shared with every organization."""
    blueprint = capture(world.acme.owner).json()["id"]
    assert world.acme.owner.patch(f"{B}/{blueprint}", json={"shared": True}).status_code == 200
    return blueprint


def test_exactly_one_of_sample_key_and_blueprint_id(world, shared):
    for bad in ({"blueprint_id": shared, "sample_key": "stub_basic"}, {}, {"blueprint_id": None}, {"blueprint_id": "not-a-uuid"},
                {"sample_key": None}):
        answer = world.acme.member.post(I, json={"offering_key": "kk", "import_key": "x", **bad})
        assert answer.status_code == 422, bad
    with pytest.raises(ValidationError, match="exactly one of sample_key or blueprint_id"):
        SampleImportRequest(offering_key="kk", import_key="x")
    assert SampleImportRequest(sample_key="s", offering_key="kk", import_key="x").blueprint_id is None
    assert world.acme.member.post(I, json={"sample_key": "stub_basic", "offering_key": "plain_sample", "import_key": "s-1"}).status_code == 201


def test_the_same_organization_round_trip_reuses_its_item(world, shared, db_session):
    member = world.acme.member
    preview = member.post(I, json=body(shared, dry_run=True))
    assert preview.status_code == 200 and preview.json()["catalog"] == [
        {"sample_item_key": "rmm_1", "name": "RMM agent", "kind": "recurring_service", "unit": "each", "billing": "monthly",
         "sku": "RMM-1", "action": "mapped", "catalog_item_id": world.item, "detail": ""}]
    assert preview.json()["commercial"] is None and len(db_session.exec(select(OfferingCommercial)).all()) == 1   # nothing written
    first = member.post(I, json=body(shared))
    commercial = first.json()["commercial"]
    assert first.status_code == 201 and first.json()["created"] is True and first.json()["catalog"] == preview.json()["catalog"]
    assert (commercial["status"], commercial["revision"], commercial["is_active"], commercial["sample_key"]) == ("draft", 1, False, f"blueprint:{shared}")
    assert commercial["config"] == {"commercial_template": "stub", "currency": "USD", "unit_price": None, "catalog_item_id": world.item, "role_key": "l2"}
    assert (commercial["name"], commercial["commercial_template"], commercial["template_version"]) == ("Managed desk", "stub", "1")
    assert len(db_session.exec(select(CatalogItem)).all()) == 1                                      # the item it was captured from, reused
    issues = member.post("/api/v1/offerings/from_blueprint/commercial/validate").json()["issues"]
    assert [issue["code"] for issue in issues] == ["missing_price"]                                 # as a sample import: numbers missing
    replay = member.post(I, json=body(shared, offering_key="another_key"))
    assert (replay.status_code, replay.json()["created"], replay.json()["offering_key"], replay.json()["catalog"]) == (200, False, "from_blueprint", [])
    assert member.post(I, json=body(shared, import_key="bp-2")).json()["code"] == "offering_key_taken"
    named = member.post(I, json=body(shared, import_key="bp-3", offering_key="named", name="My desk"))
    assert named.status_code == 201 and named.json()["commercial"]["name"] == "My desk"


def test_another_organization_gets_zero_priced_items_and_nothing_of_the_source(world, shared, db_session):
    globex = world.globex
    preview = globex.member.post(I, json=body(shared, dry_run=True))
    assert preview.status_code == 200 and [(e["action"], e["catalog_item_id"]) for e in preview.json()["catalog"]] == [("create", None)]
    created = globex.member.post(I, json=body(shared))
    assert created.status_code == 201
    (entry,) = created.json()["catalog"]
    item = db_session.exec(select(CatalogItem).where(CatalogItem.organization_id == GLOBEX)).one()
    assert (entry["action"], entry["catalog_item_id"]) == ("create", str(item.id)) and str(item.id) != world.item
    assert (item.sku, item.name, item.unit_price, item.unit_cost, item.source) == ("RMM-1", "RMM agent", Decimal("0.00"), None, "sample")
    commercial = created.json()["commercial"]
    assert commercial["config"]["catalog_item_id"] == str(item.id) and commercial["config"]["unit_price"] is None
    assert commercial["sample_key"] == f"blueprint:{shared}"
    row = db_session.exec(select(OfferingCommercial).where(OfferingCommercial.organization_id == GLOBEX)).one()
    assert row.status == "draft" and world.item not in row.config_json
    answers = [preview, created, globex.member.post(I, json=body(shared)), globex.owner.get("/api/v1/offerings/from_blueprint/commercial"),
               globex.owner.get("/api/v1/catalog/items"), globex.member.post("/api/v1/offerings/from_blueprint/commercial/validate")]
    for answer in answers:
        assert answer.status_code in (200, 201) and [word for word in NEVER[:5] + (world.item,) if word in answer.text] == [], answer.request.url
    conflict = globex.member.post(I, json=body(shared, offering_key="second", import_key="bp-2"))    # its own RMM-1 now exists
    assert conflict.status_code == 409 and conflict.json()["code"] == "catalog_conflict" and "source_item_id" not in conflict.text
    mapped = globex.member.post(I, json=body(shared, offering_key="second", import_key="bp-2", catalog_mapping={"rmm_1": str(item.id)}))
    assert mapped.status_code == 201 and mapped.json()["catalog"][0]["action"] == "mapped"
    assert len(db_session.exec(select(CatalogItem)).all()) == 2                                      # ACME's and GLOBEX's, no third
    assert world.acme.owner.get("/api/v1/offerings/from_blueprint/commercial").status_code == 404   # the draft is GLOBEX's alone


def test_a_mapping_the_caller_gives_wins_over_the_source_item(world, shared):
    other = world.acme.owner.post("/api/v1/catalog/items", json={"name": "Other", "kind": "recurring_service", "billing": "monthly", "unit_price": 0}).json()["id"]
    answer = world.acme.member.post(I, json=body(shared, catalog_mapping={"rmm_1": other}))
    assert answer.json()["catalog"][0]["catalog_item_id"] == other and answer.json()["commercial"]["config"]["catalog_item_id"] == other


def test_archived_unshared_unknown_and_unavailable(world, shared, db_session):
    acme, globex, one = world.acme, world.globex, f"{B}/{shared}"
    assert globex.member.post(I, json=body(str(uuid4()))).json()["code"] == "blueprint_not_found"
    assert globex.owner.put("/api/v1/offering-templates/stub/activation", json={"enabled": False}).status_code == 200
    off = globex.member.post(I, json=body(shared))
    by_sample = globex.member.post(I, json={"sample_key": "stub_basic", "offering_key": "ss", "import_key": "s-1"})
    assert off.status_code == by_sample.status_code >= 400 and off.json()["code"] == by_sample.json()["code"]   # the template must be on
    assert globex.owner.put("/api/v1/offering-templates/stub/activation", json={"enabled": True}).status_code == 200
    assert acme.owner.patch(one, json={"shared": False}).status_code == 200
    unshared = globex.member.post(I, json=body(shared))
    assert unshared.status_code == 404 and unshared.json()["code"] == "blueprint_not_found"
    assert acme.owner.patch(one, json={"shared": True, "status": "archived"}).status_code == 200
    assert globex.member.post(I, json=body(shared)).json()["code"] == "blueprint_not_found"          # archived: not theirs to see
    archived = acme.member.post(I, json=body(shared))
    assert archived.status_code == 409 and archived.json()["code"] == "blueprint_archived"
    assert acme.member.post(I, json=body(shared, dry_run=True)).json()["code"] == "blueprint_archived"
    assert acme.owner.patch(one, json={"status": "active"}).status_code == 200
    row = db_session.get(OfferingBlueprint, UUID(shared))
    row.template_version = "0"; db_session.add(row); db_session.commit()
    stale = acme.member.post(I, json=body(shared))
    assert stale.status_code == 409 and stale.json()["code"] == "commercial_template_unavailable"
    assert db_session.exec(select(OfferingCommercial).where(OfferingCommercial.organization_id == GLOBEX)).all() == []
    assert len(db_session.exec(select(OfferingCommercial)).all()) == 1                               # only "one": nothing was imported
