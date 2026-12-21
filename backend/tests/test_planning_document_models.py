import json
from typing import get_args
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.db import get_session
from app.main import app
from app.models import Client, PlanningDocument, PlanningDocumentVersion, Proposal
from app.schemas.proposal import ProposalRead
from app.services.planning_documents.catalog import (
    DOCUMENT_CATALOG,
    BiddingMethodology,
    DocumentKind,
    DocumentProfile,
    planning_settings,
)
from app.services.planning_documents.templates import READY_MADE, template_defaults


def profile_defaults(key: str) -> dict:
    return template_defaults(READY_MADE[key])


LEGACY_KINDS = (
    "lean_canvas", "brd", "frd", "nfr", "ux", "backend", "openapi", "database", "jira_plan", "jira_register",
)
SERVICE_KINDS = (  # Phase 16 (OD-7)
    "creative_brief", "service_catalog", "assessment_scope", "service_levels", "raci", "delivery_plan", "governance",
    "incident_response", "compliance_mapping", "risk_register",
)
ALL_KINDS = LEGACY_KINDS + SERVICE_KINDS
SOFTWARE_KINDS = tuple(kind for kind in LEGACY_KINDS if kind != "openapi")  # openapi is retired (FB-18)


def test_catalog_and_profile_defaults() -> None:
    assert tuple(DOCUMENT_CATALOG) == ALL_KINDS
    assert set(get_args(DocumentKind)) == set(ALL_KINDS)
    assert get_args(DocumentProfile)[0] is str  # a template key (FB-16); the four stored keys still resolve
    assert {"general", "software_development", "planning", "gov"} <= set(READY_MADE)
    assert set(get_args(BiddingMethodology)) == {"sfp", "story_points", "bottom_up", "mixed"}

    for kind, entry in DOCUMENT_CATALOG.items():
        assert entry["title"]
        assert entry["formats"][:2] == ("markdown", "json")
        assert all(DOCUMENT_CATALOG[dependency]["order"] < entry["order"] for dependency in entry["dependencies"])
    assert DOCUMENT_CATALOG["openapi"]["formats"] == ("markdown", "json", "yaml")
    assert DOCUMENT_CATALOG["database"]["formats"] == ("markdown", "json", "svg")
    assert DOCUMENT_CATALOG["jira_plan"]["formats"] == ("markdown", "json", "csv")
    assert DOCUMENT_CATALOG["jira_register"]["dependencies"] == ("jira_plan",)

    assert profile_defaults("general") == {
        "profile": "general", "kinds": ["brd", "delivery_plan"], "methodology": "sfp", "max_block_hours": None,
    }
    assert profile_defaults("software_development") == {
        "profile": "software_development", "kinds": list(SOFTWARE_KINDS), "methodology": "story_points",
        "max_block_hours": 100,
    }
    assert profile_defaults("planning") == {
        "profile": "planning", "kinds": ["lean_canvas", "brd", "frd", "nfr", "ux"],
        "methodology": "bottom_up", "max_block_hours": None,
    }
    assert profile_defaults("gov") == {
        "profile": "gov", "kinds": ["brd", "frd", "nfr", "backend", "database", "compliance_mapping", "risk_register"],
        "methodology": "sfp", "max_block_hours": None,
    }

    first = profile_defaults("software_development")
    first["kinds"].clear()
    assert profile_defaults("software_development")["kinds"] == list(SOFTWARE_KINDS)


def test_feature_off_defaults_and_explicit_settings() -> None:
    proposal = Proposal(client_id=Client(company_name="Co").id, title="Legacy")
    assert planning_settings(proposal) == {
        "profile": "general", "kinds": [], "methodology": "sfp", "max_block_hours": None,
    }
    assert ProposalRead.model_validate(proposal).planning_document_kinds == []

    proposal.document_profile = "software_development"
    proposal.planning_document_kinds_json = json.dumps(["brd", "jira_plan"])
    proposal.bidding_methodology = "story_points"
    proposal.max_block_hours = 100
    assert planning_settings(proposal) == {
        "profile": "software_development", "kinds": ["brd", "jira_plan"],
        "methodology": "story_points", "max_block_hours": 100,
    }


def test_planning_document_uniqueness_content_and_cascade(db_session: Session) -> None:
    client = Client(company_name="Co")
    db_session.add(client)
    db_session.commit()
    proposal = Proposal(client_id=client.id, title="Bid")
    db_session.add(proposal)
    db_session.commit()
    document = PlanningDocument(proposal_id=proposal.id, kind="brd", title="Business requirements document (BRD)")
    db_session.add(document)
    db_session.commit()
    version = PlanningDocumentVersion(
        document_id=document.id, version=1, content_json='{"problem":"manual work"}', content_sha256="a" * 64,
        channel="owner",
    )
    db_session.add(version)
    db_session.commit()
    assert version.content == {"problem": "manual work"}
    assert document.current_version == 0
    assert version.status == "draft"
    assert version.reviewed_at is None

    db_session.add(PlanningDocument(proposal_id=proposal.id, kind="brd", title="Duplicate"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    db_session.add(PlanningDocumentVersion(
        document_id=document.id, version=1, content_json="{}", content_sha256="b" * 64, channel="owner",
    ))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    db_session.delete(proposal)
    db_session.commit()
    assert db_session.exec(select(PlanningDocument)).all() == []
    assert db_session.exec(select(PlanningDocumentVersion)).all() == []


@pytest.fixture
def http(db_session: Session, tmp_path, monkeypatch):
    from app.services import msa_template_service

    monkeypatch.setattr(msa_template_service, "DOCS_DIR", tmp_path)
    (tmp_path / msa_template_service.DEFAULT_MSA_FILENAME).write_text(
        "# **Master Services Agreement**\n", encoding="utf-8")

    def override():
        yield db_session

    app.dependency_overrides[get_session] = override
    # The route and the fixture share one in-memory SQLite connection. Starting the
    # lifespan would let a background status query roll back the request transaction.
    client = TestClient(app)
    try:
        yield client, db_session
    finally:
        client.close()
        app.dependency_overrides.pop(get_session, None)


def test_proposal_settings_schema_and_route_round_trip(http) -> None:
    client, session = http
    owner = Client(company_name="Co")
    session.add(owner)
    session.commit()

    legacy = client.post("/api/v1/proposals", json={"client_id": str(owner.id), "title": "Legacy"})
    assert legacy.status_code == 200, legacy.text
    assert {key: legacy.json()[key] for key in (
        "document_profile", "planning_document_kinds", "bidding_methodology", "max_block_hours",
    )} == {
        "document_profile": "general", "planning_document_kinds": [],
        "bidding_methodology": "sfp", "max_block_hours": None,
    }

    response = client.post("/api/v1/proposals", json={
        "client_id": str(owner.id), "title": "Software", "document_profile": "software_development",
        "planning_document_kinds": ["brd", "frd"], "bidding_methodology": "story_points", "max_block_hours": 100,
    })
    assert response.status_code == 200, response.text
    proposal_id = UUID(response.json()["id"])
    assert response.json()["planning_document_kinds"] == ["brd", "frd"]
    proposal = session.get(Proposal, proposal_id)
    assert proposal.planning_document_kinds_json == '["brd", "frd"]'

    changed = client.patch(f"/api/v1/proposals/{proposal_id}", json={"document_profile": "planning"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["document_profile"] == "planning"
    assert changed.json()["planning_document_kinds"] == ["brd", "frd"]
    assert changed.json()["bidding_methodology"] == "story_points"
    assert changed.json()["max_block_hours"] == 100

    updated = client.patch(f"/api/v1/proposals/{proposal_id}", json={
        "planning_document_kinds": ["nfr"], "bidding_methodology": "mixed", "max_block_hours": None,
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["planning_document_kinds"] == ["nfr"]
    assert updated.json()["bidding_methodology"] == "mixed"
    assert updated.json()["max_block_hours"] is None

    detail = client.get(f"/api/v1/proposals/{proposal_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["planning_document_kinds"] == ["nfr"]
    assert "planning_document_kinds_json" not in detail.json()


def test_proposal_settings_reject_unknown_kinds_and_invalid_cap(http) -> None:
    client, session = http
    owner = Client(company_name="Co")
    session.add(owner)
    session.commit()

    unknown = client.post("/api/v1/proposals", json={
        "client_id": str(owner.id), "title": "Bad", "planning_document_kinds": ["custom"],
    })
    assert unknown.status_code == 422
    zero_cap = client.post("/api/v1/proposals", json={
        "client_id": str(owner.id), "title": "Bad", "max_block_hours": 0,
    })
    assert zero_cap.status_code == 422

    proposal = Proposal(client_id=owner.id, title="Bid")
    session.add(proposal)
    session.commit()
    null_kinds = client.patch(f"/api/v1/proposals/{proposal.id}", json={"planning_document_kinds": None})
    assert null_kinds.status_code == 422
