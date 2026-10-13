from pathlib import Path

import app.services.document_service as docs
from app.models import Client, Proposal
from app.services.msa_template_service import DEFAULT_MSA_FILENAME, list_msa_templates

MSA_2026 = Path(__file__).resolve().parents[2] / "docs" / "MSA-2026.md"


def test_msa_2026_is_the_default_template() -> None:
    assert DEFAULT_MSA_FILENAME == "MSA-2026.md"
    assert Proposal(client_id=Client().id, title="t").msa_template == "MSA-2026.md"
    defaults = [t.filename for t in list_msa_templates() if t.is_default]
    assert defaults == ["MSA-2026.md"]


def test_upwork_safe_scrubs_the_msa_2026_address_completely() -> None:
    first_paragraph = MSA_2026.read_text(encoding="utf-8").split("\n\n")[1]
    proposal = Proposal(client_id=Client().id, title="t", upwork_safe=True)
    scrubbed = docs._upwork_safe_text(first_paragraph, proposal, None)
    for fragment in ("118 Broadway", "#221", "78205", "San Antonio"):
        assert fragment not in scrubbed


import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine
from sqlalchemy.pool import StaticPool

from app.core.db import get_session
from app.main import app


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        client = Client(company_name="Lighting Maintenance Inc.", contact_name="Michael Yoder")
        s.add(client)
        s.commit()
        proposal = Proposal(client_id=client.id, title="LMI")
        s.add(proposal)
        s.commit()
        s.refresh(proposal)
        app.dependency_overrides[get_session] = lambda: s
        try:
            yield TestClient(app), s, proposal
        finally:
            app.dependency_overrides.clear()


def test_msa_fields_are_stored_and_returned(api) -> None:
    http, s, proposal = api
    fields = {"client_entity_type": "corporation", "sow_warranty_days": 30, "commitment_package": False}
    response = http.patch(f"/api/v1/proposals/{proposal.id}", json={"msa_fields": fields})
    assert response.status_code == 200 and response.json()["msa_fields"] == fields
    s.refresh(proposal)
    assert json.loads(proposal.msa_fields_json) == fields and proposal.msa_fields == fields
    assert http.get(f"/api/v1/proposals/{proposal.id}").json()["msa_fields"] == fields
