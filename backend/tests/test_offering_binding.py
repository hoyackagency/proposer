"""A proposal bound to an offering takes its planning settings and review gate."""

import json
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.main import app
from app.models import Campaign, Client, Proposal
from app.services.offering_binding import effective_review_gate



@pytest.fixture
def api():
    return TestClient(app)


@pytest.fixture
def client_id(api, db_session):
    owner = Client(company_name="Co")
    db_session.add(owner)
    db_session.commit()
    return str(owner.id)


def offering(api, key="greenfield", gate=True, active=True, **planning):
    plan = {"enabled": True, "document_profile": "software_development", "kinds": ["brd", "jira_plan"],
            "methodology": "story_points", "max_block_hours": 100}
    plan.update(planning)
    created = api.post("/api/v1/offerings", json={
        "name": key.title(), "profile": {"key": key, "planning": plan, "review_gate_default": gate}})
    assert created.status_code == 201, created.text
    if not active:
        from app.core import db
        with Session(db.engine) as session:
            row = session.get(Campaign, UUID(created.json()["id"]))
            row.is_active = False
            session.add(row)
            session.commit()
    return created.json()


def create(api, client_id, **extra):
    return api.post("/api/v1/proposals", json={"client_id": client_id, "title": "T", "msa_template": "none", **extra})


def test_create_with_offering_applies_planning(api, client_id):
    off = offering(api)
    res = create(api, client_id, offering_key="greenfield")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["document_profile"] == "software_development"
    assert body["planning_document_kinds"] == ["brd", "jira_plan"]
    assert body["bidding_methodology"] == "story_points"
    assert body["max_block_hours"] == 100
    assert body["offering_key"] == "greenfield" and body["offering_id"] == off["id"]
    assert off["id"] in json.loads(body["campaign_ids_json"])


def test_explicit_request_values_win(api, client_id):
    offering(api)
    body = create(api, client_id, offering_key="greenfield", max_block_hours=80).json()
    assert body["max_block_hours"] == 80
    assert body["bidding_methodology"] == "story_points"
    body = create(api, client_id, offering_key="greenfield", bidding_methodology="sfp").json()
    assert body["bidding_methodology"] == "sfp" and body["max_block_hours"] == 100


def test_unknown_or_inactive_offering_422_and_nothing_created(api, client_id, db_session):
    offering(api, key="retired", active=False)
    for key in ("nope_key", "retired"):
        assert create(api, client_id, offering_key=key).status_code == 422
    assert db_session.exec(select(Proposal)).first() is None
    assert api.get("/api/v1/proposals").json() == []


def test_bind_later_keeps_owner_edited_settings(api, client_id):
    offering(api)
    pid = create(api, client_id, max_block_hours=40).json()["id"]
    patched = api.patch(f"/api/v1/proposals/{pid}", json={"offering_key": "greenfield"}).json()
    assert patched["offering_key"] == "greenfield"
    assert patched["max_block_hours"] == 40
    assert patched["document_profile"] == "general" and patched["planning_document_kinds"] == []
    pid2 = create(api, client_id).json()["id"]
    api.patch(f"/api/v1/proposals/{pid2}", json={"bidding_methodology": "story_points"})
    kept = api.patch(f"/api/v1/proposals/{pid2}", json={"offering_key": "greenfield"}).json()
    assert kept["offering_key"] == "greenfield"
    assert kept["planning_document_kinds"] == [] and kept["max_block_hours"] is None
    assert api.patch(f"/api/v1/proposals/{pid2}", json={"offering_key": "nope_key"}).status_code == 422


def test_effective_review_gate_precedence(api, client_id, db_session):
    offering(api, gate=True)
    pid = create(api, client_id, offering_key="greenfield").json()["id"]
    body = api.get(f"/api/v1/proposals/{pid}").json()
    assert body["review_gate"] is None and body["effective_review_gate"] is True
    patched = api.patch(f"/api/v1/proposals/{pid}", json={"review_gate": False}).json()
    assert patched["effective_review_gate"] is False
    proposal = db_session.get(Proposal, UUID(pid))
    assert effective_review_gate(db_session, proposal) is False
    proposal.review_gate = None
    assert effective_review_gate(db_session, proposal) is True


def test_no_offering_unchanged_defaults(api, client_id):
    body = create(api, client_id).json()
    assert body["offering_key"] is None and body["offering_id"] is None
    assert body["document_profile"] == "general" and body["bidding_methodology"] == "sfp"
    assert body["planning_document_kinds"] == [] and body["max_block_hours"] is None
    assert body["review_gate"] is None and body["effective_review_gate"] is False
    assert body["campaign_ids_json"] == "[]"
