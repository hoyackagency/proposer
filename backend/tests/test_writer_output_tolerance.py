"""Model output shapes seen in the ACME E2E run (docs/hermes-e2e-report.md)."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import app.api.routes.agents as agent_routes
from app.services import proposal_writer_service as writer
from app.core.db import get_session
from app.main import app
from app.models import Client, Proposal
from app.schemas.proposal_writer import PricingCostModel
from tests.test_exhibits_writer import writer_draft


def test_writer_accepts_unescaped_paragraph_breaks_and_tabs_without_changing_fields():
    raw = writer_draft().model_dump_json().replace("Plan the pilot.", "Intake\n\nStage one:\tPilot.")
    draft = writer._writer_draft(raw, fixed_price=True, decline=lambda _: pytest.fail("unexpected correction"))
    assert draft.overview_objectives == "Intake\n\nStage one:\tPilot."


@pytest.mark.parametrize("bad", ["Intake\x00\nPilot", 'Intake\n"unterminated'])
def test_writer_rejects_binary_control_characters_and_broken_syntax(bad):
    raw = writer_draft().model_dump_json().replace("Plan the pilot.", bad)
    with pytest.raises(ValidationError):
        writer._writer_draft(raw, fixed_price=False, decline=lambda _: pytest.fail("unexpected correction"))


def test_constraint_rationale_list_is_joined_into_a_string() -> None:
    model = PricingCostModel(constraint_rationale=["Phase one is limited.", "No big-bang implementation."])
    assert model.constraint_rationale == "Phase one is limited. No big-bang implementation."
    assert PricingCostModel(constraint_rationale=None).constraint_rationale == ""
    assert PricingCostModel(constraint_rationale="plain").constraint_rationale == "plain"


@pytest.fixture
def client_and_proposal():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        client = Client(company_name="Golden Co", billing_rate=150)
        db.add(client)
        db.commit()
        proposal = Proposal(client_id=client.id, title="T")
        db.add(proposal)
        db.commit()
        proposal_id = proposal.id

    def override():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_session] = override
    yield TestClient(app), proposal_id
    app.dependency_overrides.pop(get_session, None)


def test_schema_mismatch_in_model_output_is_a_502_not_a_404(client_and_proposal, monkeypatch) -> None:
    http, proposal_id = client_and_proposal

    def bad_output(*args, **kwargs):
        PricingCostModel.model_validate({"total_hours": "lots"})

    monkeypatch.setattr(agent_routes, "run_proposal_writer", bad_output)
    for path, body in (("write-from-input", {"input_text": "notes"}), ("write-proposal", {})):
        response = http.post(f"/api/v1/proposals/{proposal_id}/agents/{path}", json=body)
        assert response.status_code == 502, (path, response.text)
        assert "did not match" in response.json()["detail"]
    missing = http.post(f"/api/v1/proposals/{uuid4()}/agents/write-proposal", json={})
    assert missing.status_code == 404
