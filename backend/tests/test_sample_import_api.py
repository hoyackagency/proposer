from decimal import Decimal
from uuid import uuid4

from sqlmodel import Session, select

from app.models import Campaign, OfferingCommercial
from app.models.quote import CatalogItem
from app.offer_templates.contracts import sample_item_placeholder
from app.schemas.offer_template import SampleImportRequest
from app.services.offer_templates import lifecycle, samples
from tests.offer_template_api import clients, offer_templates_on  # noqa: F401
from tests.offer_template_fixtures import STUB_KEY, stub_template  # noqa: F401
from tests.settings_fixtures import ACME, GLOBEX, http, signed_in  # noqa: F401
from tests.test_offerings_api import body as offering_body

I = "/api/v1/offerings/import-sample"
BODY = {"sample_key": "stub_basic", "offering_key": "stub_one", "import_key": "imp-1"}

def _ready(signed_in, organization_id=ACME):
    org = clients(signed_in, organization_id)
    org.owner.put("/api/v1/offering-templates/stub/activation", json={"enabled": True})
    return org

def test_dry_run_previews_and_writes_nothing(signed_in, db_session, stub_template, offer_templates_on):   # FT-03
    preview = _ready(signed_in).member.post(I, json={**BODY, "dry_run": True})
    assert preview.status_code == 200
    assert preview.json() == {"dry_run": True, "created": False, "offering_key": "stub_one", "commercial": None, "catalog": [
        {"sample_item_key": "widget", "name": "Widget", "kind": "recurring_service", "unit": "each", "billing": "monthly",
         "sku": "SAMPLE-WIDGET", "action": "create", "catalog_item_id": None, "detail": ""}]}
    assert db_session.exec(select(CatalogItem)).all() == [] and db_session.exec(select(OfferingCommercial)).all() == []

def test_import_is_an_inactive_draft_and_idempotent(signed_in, db_session, stub_template, offer_templates_on):   # AC-02, FT-03
    acme = _ready(signed_in)
    placeholder = str(sample_item_placeholder("stub_basic", "widget"))
    assert samples.find_sample("stub_basic")[1].config["catalog_item_id"] == placeholder
    first = acme.member.post(I, json=BODY)
    commercial = first.json()["commercial"]
    assert first.status_code == 201 and first.json()["created"] is True
    assert (commercial["status"], commercial["revision"], commercial["sample_key"], commercial["is_active"]) == ("draft", 1, "stub_basic", False)
    item = db_session.exec(select(CatalogItem)).one()
    assert (item.sku, item.unit_price, item.unit_cost, item.source, item.organization_id) == ("SAMPLE-WIDGET", Decimal("0.00"), None, "sample", ACME)
    assert commercial["config"]["catalog_item_id"] == str(item.id) != placeholder and commercial["config"]["unit_price"] is None
    campaign = db_session.exec(select(Campaign).where(Campaign.offering_key == "stub_one")).one()
    assert (campaign.kind, campaign.is_active, campaign.name, campaign.default_deliverables_json) == ("offering", False, "Stub offering", '["One"]')
    assert acme.member.get("/api/v1/offerings").json() == []                    # not in the offering list or the picker
    listed = [c["is_active"] for c in acme.member.get("/api/v1/campaigns").json() if c["offering_key"] == "stub_one"]
    assert listed == [False]                                                    # GET /campaigns lists every row, unchanged (record 9.8)
    replay = acme.member.post(I, json={**BODY, "offering_key": "another_key"})  # the same key, a different body
    assert replay.status_code == 200 and replay.json()["created"] is False and replay.json()["commercial"]["offering_key"] == "stub_one"
    assert (replay.json()["offering_key"], replay.json()["dry_run"], replay.json()["catalog"]) == ("stub_one", False, [])
    assert len(db_session.exec(select(OfferingCommercial)).all()) == 1 and len(db_session.exec(select(CatalogItem)).all()) == 1
    assert acme.member.post(I, json={**BODY, "import_key": "imp-2"}).json()["code"] == "offering_key_taken"            # 409
    conflict = acme.member.post(I, json={**BODY, "offering_key": "stub_two", "import_key": "imp-3"})
    assert conflict.status_code == 409 and conflict.json()["code"] == "catalog_conflict"
    assert (conflict.json()["conflicts"][0]["sample_item_key"], conflict.json()["conflicts"][0]["catalog_item_id"]) == ("widget", str(item.id))
    assert f"\nwidget: {item.id}" in conflict.json()["detail"]                  # what to map, for a caller who sees only detail
    mapped = acme.member.post(I, json={**BODY, "offering_key": "stub_two", "import_key": "imp-3", "catalog_mapping": {"widget": str(item.id)}})
    assert mapped.status_code == 201 and mapped.json()["catalog"][0]["action"] == "mapped"
    assert mapped.json()["commercial"]["config"]["catalog_item_id"] == str(item.id) and len(db_session.exec(select(CatalogItem)).all()) == 1
    assert acme.member.post(I, json={**BODY, "sample_key": "nope", "import_key": "imp-4"}).json()["code"] == "unknown_sample"   # 404
    stranger = acme.member.post(I, json={**BODY, "offering_key": "stub_three", "import_key": "imp-5", "catalog_mapping": {"widget": str(uuid4())}})
    assert stranger.status_code == 404 and stranger.json()["code"] == "catalog_item_not_found"
    assert acme.member.post(I, json={**BODY, "import_key": "has space"}).status_code == 422
    globex = _ready(signed_in, GLOBEX)                                 # the same keys are free in another organization
    assert globex.member.post(I, json=BODY).status_code == 201 and len(db_session.exec(select(OfferingCommercial)).all()) == 3

def test_two_imports_with_one_key_make_one_draft(db_session, stub_template, monkeypatch):                 # AC-02 under a retry
    lifecycle.set_activation(db_session, STUB_KEY, True)
    find, raced = samples.find_sample, []
    def the_rival_lands_first(sample_key):        # after this import has looked for its key and found nothing
        if not raced:
            raced.append(True)
            with Session(db_session.get_bind()) as other:
                assert samples.import_sample(other, SampleImportRequest(**BODY)).created is True
        return find(sample_key)
    monkeypatch.setattr(samples, "find_sample", the_rival_lands_first)
    result = samples.import_sample(db_session, SampleImportRequest(**BODY))
    assert result.created is False and result.commercial.offering_key == "stub_one"
    assert len(db_session.exec(select(OfferingCommercial)).all()) == 1 and len(db_session.exec(select(CatalogItem)).all()) == 1

def test_clone_is_an_independent_draft(signed_in, db_session, stub_template, offer_templates_on):   # AC-01, AC-02, FT-04
    acme = _ready(signed_in); acme.member.post(I, json=BODY)
    cloned = acme.member.post("/api/v1/offerings/stub_one/clone", json={"offering_key": "stub_custom", "name": "Custom"})
    made = cloned.json()
    assert cloned.status_code == 201
    assert (made["offering_key"], made["name"], made["status"], made["revision"], made["commercial_template"], made["is_active"]) == (
        "stub_custom", "Custom", "draft", 1, "stub", False)
    acme.member.put("/api/v1/offerings/stub_custom/commercial", json={"config": {**made["config"], "unit_price": "5"}, "expected_revision": 1})
    assert acme.member.get("/api/v1/offerings/stub_one/commercial").json()["config"]["unit_price"] is None
    assert [r.commercial_template for r in db_session.exec(select(OfferingCommercial)).all()] == ["stub", "stub"]   # one template, two offerings
    assert acme.member.post("/api/v1/offerings/stub_one/clone", json={"offering_key": "stub_custom", "name": "X"}).json()["code"] == "offering_key_taken"
    acme.owner.post("/api/v1/offerings", json=offering_body("legacy_one"))
    assert acme.member.post("/api/v1/offerings/legacy_one/clone", json={"offering_key": "l2", "name": "X"}).json()["code"] == "offering_not_templated"

def test_a_disabled_template_refuses_import_and_clone(signed_in, db_session, stub_template, offer_templates_on):   # AC-19
    acme = _ready(signed_in); acme.member.post(I, json=BODY)
    acme.owner.put("/api/v1/offering-templates/stub/activation", json={"enabled": False})
    for refused in (acme.member.post(I, json={**BODY, "offering_key": "stub_two", "import_key": "imp-9"}),
                    acme.member.post("/api/v1/offerings/stub_one/clone", json={"offering_key": "stub_c", "name": "C"})):
        assert refused.status_code == 409 and refused.json()["code"] == "commercial_template_disabled"
    assert acme.member.get("/api/v1/offerings/stub_one/commercial").status_code == 200


def _boom(*args, **kwargs):
    raise RuntimeError("the commercial row could not be stored")


def test_a_failure_after_the_campaign_is_made_leaves_no_campaign(db_session, stub_template, monkeypatch):   # AC-02
    lifecycle.set_activation(db_session, STUB_KEY, True)
    samples.import_sample(db_session, SampleImportRequest(**{**BODY, "offering_key": "stub_src", "import_key": "src"}))
    monkeypatch.setattr(lifecycle, "create_commercial", _boom)
    widget = db_session.exec(select(CatalogItem)).one().id
    for attempt in (lambda: samples.import_sample(db_session, SampleImportRequest(
                        **{**BODY, "offering_key": "stub_x", "import_key": "x", "catalog_mapping": {"widget": widget}})),
                    lambda: lifecycle.clone(db_session, "stub_src", offering_key="stub_y", name="Y")):
        try:
            attempt()
        except RuntimeError:
            pass
        else:
            raise AssertionError("the failure should propagate")
    keys = {c.offering_key for c in db_session.exec(select(Campaign)).all()}
    assert "stub_x" not in keys and "stub_y" not in keys and "stub_src" in keys
    assert len(db_session.exec(select(OfferingCommercial)).all()) == 1


def test_an_archived_offering_cannot_be_cloned(signed_in, db_session, stub_template, offer_templates_on):
    acme = _ready(signed_in); acme.member.post(I, json=BODY)
    row = db_session.exec(select(OfferingCommercial)).one()
    row.status = "archived"; db_session.add(row); db_session.commit()
    refused = acme.member.post("/api/v1/offerings/stub_one/clone", json={"offering_key": "stub_c", "name": "C"})
    assert refused.status_code == 409 and refused.json()["code"] == "offering_archived"


def test_a_rival_import_with_the_same_key_found_only_at_the_insert_is_replayed(db_session, stub_template, monkeypatch):   # AC-02
    """The rival's commit lands after this import's replay check and offering-key check, so its own campaign is already
    stored when its commercial row collides on import_key. (The single-connection SQLite harness cannot interleave a
    rival commit after this import has flushed, so the rival lands first and the replay check is told it found nothing.)"""
    lifecycle.set_activation(db_session, STUB_KEY, True)
    rival = samples.import_sample(db_session, SampleImportRequest(**{**BODY, "offering_key": "stub_two"}))
    replay, missed = samples._replay, []
    def misses_once(session, import_key):
        if not missed:
            missed.append(True)
            return None
        return replay(session, import_key)
    monkeypatch.setattr(samples, "_replay", misses_once)
    widget = str(db_session.exec(select(CatalogItem)).one().id)
    late = samples.import_sample(db_session, SampleImportRequest(**{**BODY, "offering_key": "stub_three", "catalog_mapping": {"widget": widget}}))
    assert late.created is False and late.commercial == rival.commercial                  # the rival's draft, not a 500
    assert [c.offering_key for c in db_session.exec(select(Campaign)).all()] == ["stub_two"]   # its own campaign was removed
    assert len(db_session.exec(select(OfferingCommercial)).all()) == 1
