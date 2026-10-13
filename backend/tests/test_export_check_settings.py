# backend/tests/test_export_check_settings.py
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.db import get_session
from app.main import app
from app.models import GeneratedDocument
from app.schemas.company_profile import CompanyProfile
from app.schemas.document import GeneratedDocumentRead


@pytest.fixture
def http():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)

    def session_override():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_check_severities_validate_ids_and_values() -> None:
    assert CompanyProfile(check_severities={"stray_dollars": "off"}).check_severities == {"stray_dollars": "off"}
    with pytest.raises(ValidationError):
        CompanyProfile(check_severities={"no_such_check": "warn"})
    with pytest.raises(ValidationError):
        CompanyProfile(check_severities={"placeholder": "loud"})


def test_profile_route_round_trips_and_rejects_unknown(http) -> None:
    profile = http.get("/api/v1/company-profile").json()
    assert profile["check_severities"] == {}
    profile["check_severities"] = {"layout_overflow": "off"}
    assert http.put("/api/v1/company-profile", json=profile).json()["check_severities"] == {"layout_overflow": "off"}
    profile["check_severities"] = {"bogus": "off"}
    assert http.put("/api/v1/company-profile", json=profile).status_code == 422


def test_export_checks_listing(http) -> None:
    rows = http.get("/api/v1/company-profile/export-checks").json()
    assert [r["id"] for r in rows][:2] == ["placeholder", "msa_missing"]
    assert {r["id"]: r["default"] for r in rows}["stray_dollars"] == "warn"
    assert all(r["description"] for r in rows)


def test_document_read_exposes_the_parsed_report() -> None:
    record = GeneratedDocument(proposal_id=uuid4(), format="pdf",
                               storage_key="/x.pdf", filename="x.pdf", check_report_json='{"format": "pdf", "forced": true, "findings": [], "overridden": ["placeholder"]}')
    read = GeneratedDocumentRead.model_validate(record)
    assert read.check_report["forced"] is True and read.check_report["overridden"] == ["placeholder"]
    assert GeneratedDocumentRead.model_validate(GeneratedDocument(proposal_id=record.proposal_id, format="md", storage_key="s", filename="f")).check_report is None
