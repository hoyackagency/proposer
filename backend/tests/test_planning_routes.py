import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.db import get_session
from app.main import app
from app.models import Client, Proposal

SAAS = {
    "engagement_kind": "greenfield", "functional_areas": 8, "has_ux": True, "ux_views": 12, "prototype": True,
    "external_integrations": 3, "research_items": 2, "compliance_or_nfr": True,
}


@pytest.fixture
def client():
    # StaticPool: TestClient runs sync routes on worker threads, and SQLite's default
    # per-thread pool would hand each thread its own empty in-memory database.
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)

    def override():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = override
    try:
        with Session(engine) as session:
            owner = Client(company_name="Golden Co", billing_rate=150)
            session.add(owner)
            session.commit()
            proposal = Proposal(client_id=owner.id, title="Planning")
            session.add(proposal)
            session.commit()
            proposal_id = str(proposal.id)
        yield TestClient(app), proposal_id
    finally:
        app.dependency_overrides.clear()


def test_catalog_endpoint_lists_items_and_rules(client) -> None:
    api, _ = client
    response = api.get("/api/v1/pricing/planning/catalog")
    assert response.status_code == 200
    body = response.json()
    assert body["catalog_version"] == "2026-10-09.1"
    assert body["efficiency_factor"] == 5.0
    assert {item["key"] for item in body["items"]} >= {"intake", "frd", "ux_views", "prototype", "code_planning", "story_points", "audit_findings"}
    assert body["floors"] == {"poc_hours": 16, "sprint_hours": 100}
    assert body["ceiling_hours"] == 1000


def test_quote_endpoint_is_stateless(client) -> None:
    api, _ = client
    response = api.post("/api/v1/pricing/planning/quote", json={"scope": SAAS, "billing_rate": 150})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["fixed_fee"] == 15000 and body["billed_hours"] == 100 and body["tier"] == "sprint"
    assert body["scope"]["ux_views"] == 12
    assert len(body["line_items"]) == 16


def test_quote_endpoint_rejects_incoherent_scope(client) -> None:
    api, _ = client
    bad = dict(SAAS, prototype=True, ux_views=0)
    response = api.post("/api/v1/pricing/planning/quote", json={"scope": bad, "billing_rate": 150})
    assert response.status_code == 422
    assert "prototype" in response.text
    assert api.post("/api/v1/pricing/planning/quote", json={"scope": SAAS, "billing_rate": 0}).status_code == 422


def test_proposal_planning_pricing_creates_a_planning_fixed_row(client) -> None:
    api, proposal_id = client
    response = api.post(f"/api/v1/proposals/{proposal_id}/pricing/planning", json={"scope": SAAS})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model_type"] == "planning_fixed"
    assert body["hourly_rate"] == 150 and body["total_project_budget"] == 15000 and body["estimated_hours"] == 100
    assert json.loads(body["value_outputs_json"])["fixed_fee"] == 15000
    assert json.loads(body["value_inputs_json"])["functional_areas"] == 8
    listed = api.get(f"/api/v1/proposals/{proposal_id}/pricing").json()
    assert [row["model_type"] for row in listed] == ["planning_fixed"]
    explicit = api.post(f"/api/v1/proposals/{proposal_id}/pricing/planning", json={"scope": SAAS, "billing_rate": 175})
    assert explicit.json()["total_project_budget"] == 17500


def test_proposal_planning_pricing_404_and_422(client) -> None:
    api, proposal_id = client
    assert api.post(f"/api/v1/proposals/{uuid4()}/pricing/planning", json={"scope": SAAS}).status_code == 404
    bad = dict(SAAS, engagement_kind="audit", repos_or_locations=0)
    assert api.post(f"/api/v1/proposals/{proposal_id}/pricing/planning", json={"scope": bad}).status_code == 422


def test_write_from_input_rejects_t_and_m_with_a_planning_kind(client) -> None:
    api, proposal_id = client
    response = api.post(
        f"/api/v1/proposals/{proposal_id}/agents/write-from-input",
        json={"input_text": "notes", "engagement_kind": "greenfield", "pricing_method": "t_and_m"},
    )
    assert response.status_code == 422
    assert "fixed_price" in response.text


def test_absurd_billing_rate_is_a_422_not_a_500(client) -> None:
    api, proposal_id = client
    assert api.post("/api/v1/pricing/planning/quote", json={"scope": SAAS, "billing_rate": 1e30}).status_code == 422
    assert api.post(f"/api/v1/proposals/{proposal_id}/pricing/planning", json={"scope": SAAS, "billing_rate": 1e30}).status_code == 422


def test_proposal_without_any_rate_cannot_be_priced(client) -> None:
    from app.services.commercial import BILLING_RATE_MISSING
    from tests.settings_fixtures import seed_hoyack_settings, with_commercial

    api, _ = client
    db = next(app.dependency_overrides[get_session]())
    seed_hoyack_settings(db)
    with_commercial(db, default_billing_rate=None)  # no organization default either (step 5: it is a setting)
    owner = Client(company_name="No Rate Co", billing_rate=None)
    db.add(owner)
    db.commit()
    proposal = Proposal(client_id=owner.id, title="Unrated")
    db.add(proposal)
    db.commit()
    response = api.post(f"/api/v1/proposals/{proposal.id}/pricing/planning", json={"scope": SAAS})
    assert response.status_code == 422 and response.json()["detail"] == BILLING_RATE_MISSING
    assert api.post(f"/api/v1/proposals/{proposal.id}/pricing/planning", json={"scope": SAAS, "billing_rate": 150}).status_code == 200


def test_invalid_planning_settings_are_a_server_error(client, monkeypatch) -> None:
    from app.services.pricing import planning as planning_module

    def broken(cls, efficiency_factor=None):
        raise planning_module.PlanningSettingsError("efficiency factor must be positive")

    monkeypatch.setattr(planning_module.PlanningRules, "from_settings", classmethod(broken))
    api, proposal_id = client
    assert api.get("/api/v1/pricing/planning/catalog").status_code == 500
    assert api.post("/api/v1/pricing/planning/quote", json={"scope": SAAS, "billing_rate": 150}).status_code == 500
    assert api.post(f"/api/v1/proposals/{proposal_id}/pricing/planning", json={"scope": SAAS}).status_code == 500
