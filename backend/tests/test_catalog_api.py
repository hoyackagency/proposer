"""Catalog items, the offering-item mapping and apply_offering_items (Task 3)."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlmodel import select

from app.main import app
from app.models import Campaign
from app.models.client import Client
from app.models.proposal import Proposal
from app.models.quote import CatalogItem, QuoteLine
from app.schemas.quote import CatalogItemCreate, CatalogItemUpdate, OfferingItemWrite, QuoteLineCreate, QuoteLineUpdate
from app.services import catalog
from tests.test_offerings_api import body as offering_body


@pytest.fixture
def api():
    return TestClient(app)


def item(**over):
    payload = {"name": "Managed monitoring", "kind": "recurring_service", "billing": "monthly", "unit_price": 2500}
    payload.update(over)
    return payload


def make(api, **over):
    resp = api.post("/api/v1/catalog/items", json=item(**over))
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_catalog_crud(api):
    created = make(api)
    assert created["unit_price"] == 2500 and created["active"] is True
    assert [i["id"] for i in api.get("/api/v1/catalog/items").json()] == [created["id"]]
    patched = api.patch(f"/api/v1/catalog/items/{created['id']}", json={"unit_price": 2750})
    assert patched.status_code == 200 and patched.json()["unit_price"] == 2750
    assert api.delete(f"/api/v1/catalog/items/{created['id']}").status_code == 204
    assert api.get(f"/api/v1/catalog/items/{created['id']}").status_code == 404
    assert api.delete(f"/api/v1/catalog/items/{created['id']}").status_code == 404


def test_catalog_list_filters(api):
    a = make(api, name="Beta", sku="B")
    make(api, name="Alpha", sku="A", kind="one_time_fee", billing="one_time")
    make(api, name="Retired", active=False)
    names = [i["name"] for i in api.get("/api/v1/catalog/items").json()]
    assert names == ["Alpha", "Beta"]
    assert [i["name"] for i in api.get("/api/v1/catalog/items", params={"active": "false"}).json()] == ["Retired"]
    assert [i["name"] for i in api.get("/api/v1/catalog/items", params={"kind": "one_time_fee"}).json()] == ["Alpha"]
    assert [i["id"] for i in api.get("/api/v1/catalog/items", params={"q": "bet"}).json()] == [a["id"]]
    assert [i["id"] for i in api.get("/api/v1/catalog/items", params={"q": "B"}).json()][0] == a["id"]


def test_catalog_rejects_bad_kind_billing(api):
    resp = api.post("/api/v1/catalog/items", json=item(kind="physical_good", billing="monthly"))
    assert resp.status_code == 422


def test_duplicate_sku_conflict(api):
    make(api, sku="MON-1")
    assert api.post("/api/v1/catalog/items", json=item(sku="MON-1")).status_code == 409
    # the session is still usable and nothing was half-written
    other = make(api, sku="MON-2")
    assert api.patch(f"/api/v1/catalog/items/{other['id']}", json={"sku": "MON-1"}).status_code == 409
    assert api.get(f"/api/v1/catalog/items/{other['id']}").json()["sku"] == "MON-2"
    # patching an item to its own sku is not a conflict
    assert api.patch(f"/api/v1/catalog/items/{other['id']}", json={"sku": "MON-2"}).status_code == 200


def test_catalog_read_includes_cost_for_internal_use(api):
    created = make(api, unit_cost=1800.5)
    assert created["unit_cost"] == 1800.5
    assert api.get(f"/api/v1/catalog/items/{created['id']}").json()["unit_cost"] == 1800.5


def test_patch_null_clears_and_unsent_is_unchanged(api):
    created = make(api, sku="X-1", unit_cost=100, default_term_months=12)
    cid = created["id"]
    unchanged = api.patch(f"/api/v1/catalog/items/{cid}", json={"name": "Renamed"}).json()
    assert unchanged["sku"] == "X-1" and unchanged["unit_cost"] == 100 and unchanged["default_term_months"] == 12
    cleared = api.patch(f"/api/v1/catalog/items/{cid}", json={"sku": None, "unit_cost": None,
                                                              "default_term_months": None}).json()
    assert cleared["sku"] is None and cleared["unit_cost"] is None and cleared["default_term_months"] is None
    assert cleared["name"] == "Renamed"
    # a field that cannot be null stays unchanged when sent as null? it is rejected
    assert api.patch(f"/api/v1/catalog/items/{cid}", json={"name": None}).status_code == 422


def test_patch_revalidates_merged_kind_billing(api):
    created = make(api)
    cid = created["id"]
    # billing alone moves to a value the stored kind cannot use
    assert api.patch(f"/api/v1/catalog/items/{cid}", json={"billing": "one_time"}).status_code == 422
    # kind alone moves to a kind the stored billing cannot use
    assert api.patch(f"/api/v1/catalog/items/{cid}", json={"kind": "physical_good"}).status_code == 422
    assert api.get(f"/api/v1/catalog/items/{cid}").json()["kind"] == "recurring_service"
    ok = api.patch(f"/api/v1/catalog/items/{cid}", json={"kind": "one_time_fee", "billing": "one_time"})
    assert ok.status_code == 200
    assert api.patch("/api/v1/catalog/items/00000000-0000-0000-0000-000000000000", json={"name": "x"}).status_code == 404


def test_delete_keeps_lines_with_snapshot(api, db_session):
    created = make(api)
    proposal = _proposal(db_session)
    line = QuoteLine(proposal_id=proposal.id, item_id=created["id"] and __import__("uuid").UUID(created["id"]),
                     position=0, name="Managed monitoring", kind="recurring_service", billing="monthly",
                     unit_price=Decimal("2500"), scope_ref="x")
    db_session.add(line)
    db_session.commit()
    assert api.delete(f"/api/v1/catalog/items/{created['id']}").status_code == 204
    db_session.expire_all()
    kept = db_session.get(QuoteLine, line.id)
    assert kept is not None and kept.item_id is None and kept.name == "Managed monitoring"


def _proposal(session, title="Quote test", offering_id=None) -> Proposal:
    client = Client(company_name="Acme")
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title=title, offering_id=offering_id)
    session.add(proposal)
    session.commit()
    return proposal


def test_offering_item_mapping(api):
    api.post("/api/v1/offerings", json=offering_body())
    a, b = make(api, name="A item"), make(api, name="B item", sku="B")
    base = "/api/v1/offerings/data_pipelines/items"
    assert api.get(base).json() == []
    assert api.put(f"{base}/{b['id']}", json={"item_id": b["id"], "position": 1, "quantity": 2}).status_code == 200
    assert api.put(f"{base}/{a['id']}", json={"item_id": a["id"], "position": 0}).status_code == 200
    rows = api.get(base).json()
    assert [r["item"]["name"] for r in rows] == ["A item", "B item"]
    assert rows[1]["quantity"] == 2 and rows[1]["item_id"] == b["id"]
    assert rows[0]["item"]["unit_price"] == 2500
    # PUT again updates in place
    again = api.put(f"{base}/{b['id']}", json={"item_id": b["id"], "position": 1, "quantity": 5,
                                               "requirement": "optional"})
    assert again.status_code == 200 and again.json()["quantity"] == 5
    rows = api.get(base).json()
    assert len(rows) == 2 and rows[1]["quantity"] == 5 and rows[1]["requirement"] == "optional"
    assert api.delete(f"{base}/{a['id']}").status_code == 204
    assert [r["item_id"] for r in api.get(base).json()] == [b["id"]]
    assert api.delete(f"{base}/{a['id']}").status_code == 404
    # unknown offering and unknown item
    assert api.get("/api/v1/offerings/nope/items").status_code == 404
    assert api.put(f"/api/v1/offerings/nope/items/{a['id']}", json={"item_id": a["id"]}).status_code == 404
    assert api.delete(f"/api/v1/offerings/nope/items/{a['id']}").status_code == 404
    missing = "00000000-0000-0000-0000-000000000000"
    assert api.put(f"{base}/{missing}", json={"item_id": missing}).status_code == 404


def test_offering_item_put_path_and_body_must_agree(api):
    api.post("/api/v1/offerings", json=offering_body())
    a, b = make(api, name="A"), make(api, name="B", sku="B")
    resp = api.put(f"/api/v1/offerings/data_pipelines/items/{a['id']}", json={"item_id": b["id"]})
    assert resp.status_code == 422


def test_apply_offering_items(api, db_session):
    api.post("/api/v1/offerings", json=offering_body())
    req = make(api, name="Monitoring", description="24x7", unit_cost=1000, taxable=True, default_term_months=24)
    fee = make(api, name="Setup", sku="SETUP", kind="one_time_fee", billing="one_time", unit_price=900)
    opt = make(api, name="Extra", sku="EXTRA")
    dead = make(api, name="Dead", sku="DEAD", active=False)
    base = "/api/v1/offerings/data_pipelines/items"
    api.put(f"{base}/{req['id']}", json={"item_id": req["id"], "quantity": 3, "position": 1, "scope_note": "Prod only"})
    api.put(f"{base}/{fee['id']}", json={"item_id": fee["id"], "position": 0, "unit_price": 750, "term_months": 6})
    api.put(f"{base}/{opt['id']}", json={"item_id": opt["id"], "requirement": "optional"})
    api.put(f"{base}/{dead['id']}", json={"item_id": dead["id"]})

    offering = db_session.exec(select(Campaign).where(Campaign.offering_key == "data_pipelines")).one()
    proposal = _proposal(db_session, offering_id=offering.id)
    lines = catalog.apply_offering_items(db_session, proposal, offering)
    db_session.commit()
    assert [ln.name for ln in lines] == ["Setup", "Monitoring"]
    setup, mon = lines
    assert setup.unit_price == Decimal("750.00") and setup.term_months == 6
    assert setup.scope_ref == "Data Pipelines: Setup" and setup.quantity_basis == "offering:data_pipelines"
    assert mon.unit_price == Decimal("2500.00") and mon.term_months == 24 and mon.quantity == Decimal("3")
    assert mon.scope_ref == "Prod only" and mon.unit_cost == Decimal("1000.00") and mon.taxable is True
    assert mon.description == "24x7" and mon.kind == "recurring_service" and mon.billing == "monthly"
    assert mon.deposit_included is True and mon.proposal_id == proposal.id and str(mon.item_id) == req["id"]
    assert [ln.position for ln in lines] == [0, 1]
    # calling twice adds nothing
    assert catalog.apply_offering_items(db_session, proposal, offering) == []
    db_session.commit()
    stored = db_session.exec(select(QuoteLine).where(QuoteLine.proposal_id == proposal.id)).all()
    assert len(stored) == 2


def test_apply_offering_items_continues_positions_and_skips_existing(api, db_session):
    api.post("/api/v1/offerings", json=offering_body())
    a, b = make(api, name="A"), make(api, name="B", sku="B")
    base = "/api/v1/offerings/data_pipelines/items"
    api.put(f"{base}/{a['id']}", json={"item_id": a["id"], "position": 0})
    api.put(f"{base}/{b['id']}", json={"item_id": b["id"], "position": 1})
    offering = db_session.exec(select(Campaign).where(Campaign.offering_key == "data_pipelines")).one()
    proposal = _proposal(db_session, offering_id=offering.id)
    import uuid
    db_session.add(QuoteLine(proposal_id=proposal.id, item_id=uuid.UUID(a["id"]), position=0, name="A", kind="recurring_service",
                             billing="monthly", unit_price=Decimal("1"), scope_ref="manual"))
    db_session.commit()
    lines = catalog.apply_offering_items(db_session, proposal, offering)
    assert [ln.name for ln in lines] == ["B"] and lines[0].position == 1


def test_money_and_quantity_reject_inf_and_nan():
    for bad in (float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            CatalogItemCreate(name="x", kind="one_time_fee", billing="one_time", unit_price=bad)
        with pytest.raises(ValidationError):
            CatalogItemCreate(name="x", kind="one_time_fee", billing="one_time", unit_price=1, unit_cost=bad)
        with pytest.raises(ValidationError):
            CatalogItemUpdate(unit_price=bad)
        with pytest.raises(ValidationError):
            CatalogItemUpdate(unit_cost=bad)
        with pytest.raises(ValidationError):
            OfferingItemWrite(item_id="00000000-0000-0000-0000-000000000001", quantity=bad)
        with pytest.raises(ValidationError):
            OfferingItemWrite(item_id="00000000-0000-0000-0000-000000000001", unit_price=bad)
        with pytest.raises(ValidationError):
            QuoteLineCreate(item_id="00000000-0000-0000-0000-000000000001", scope_ref="s", quantity=bad)
        with pytest.raises(ValidationError):
            QuoteLineUpdate(unit_price=bad)


def test_inf_rejected_over_http(api):
    resp = api.post("/api/v1/catalog/items", content='{"name":"x","kind":"one_time_fee","billing":"one_time",'
                    '"unit_price":Infinity}', headers={"content-type": "application/json"})
    assert resp.status_code == 422


def test_blank_sku_is_no_sku(api):
    assert CatalogItemCreate(name="x", kind="one_time_fee", billing="one_time", unit_price=1, sku="  ").sku is None
    assert CatalogItemCreate(name="x", kind="one_time_fee", billing="one_time", unit_price=1, sku=" A1 ").sku == "A1"
    assert CatalogItemUpdate(sku="   ").sku is None and "sku" in CatalogItemUpdate(sku="   ").model_fields_set
    # two blank-sku items do not collide
    assert make(api, sku="  ")["sku"] is None
    assert make(api, sku="  ")["sku"] is None
    padded = make(api, sku=" P1 ")
    assert padded["sku"] == "P1"
    assert api.post("/api/v1/catalog/items", json=item(sku="P1")).status_code == 409
