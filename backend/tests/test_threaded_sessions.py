"""WS15: request code reads agent settings and the company profile through the session it holds, never through
an ad-hoc session on the module engine, and a failed company-profile read is never answered with the default."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

import app.core.db as db
from app.models import AgentConfig, Client, Proposal
from app.schemas.proposal_writer import ProposalWriterRequest, ProposalDraft, PricingCostModel
from app.services import llm_roles
from app.services import proposal_writer_service as pws

SERVICES = Path(__file__).resolve().parents[1] / "app" / "services"


def _engine():
    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    return engine


def _writer_config(session: Session, profile: str) -> None:
    session.add(AgentConfig(name="Writer", agent_key="proposal_writer", settings_json=json.dumps({"hermes_profile": profile})))
    session.commit()


def test_active_agent_settings_reads_the_given_session(monkeypatch):
    engine = _engine()
    with Session(engine) as session:
        _writer_config(session, "ceo")
        monkeypatch.setattr(db, "engine", _engine())  # the module engine is empty: only the given session has the row
        assert pws._active_agent_settings(session, "proposal_writer") == {"hermes_profile": "ceo"}


def test_profile_for_requires_a_session():
    with pytest.raises(TypeError):
        llm_roles.profile_for("writer")


def test_resolve_llm_config_on_detached_proposal_raises():
    with pytest.raises(RuntimeError, match="detached"):
        pws._resolve_llm_config(ProposalWriterRequest(), session=db.session_of(Proposal(title="Detached")))


def test_profile_read_error_propagates_on_the_writer_path():
    engine = _engine()
    with Session(engine) as session:
        client = Client(company_name="Acme", contact_name="Pat")
        proposal = Proposal(client_id=client.id, title="Pilot")
        session.add_all([client, proposal])
        session.commit()
        # The settings read fails on this proposal's own session (the pace no longer reads the writer's agent config).
        session.exec(text("DROP TABLE org_settings"))
        draft = ProposalDraft(overview_objectives="Plan.", issues_you_face="Manual.", solutions_that_define_success="Automate.",
                              scope_limitations=[], pricing="Rendered.", executive_summary="Pat, thank you.", adversarial_estimate_notes=[],
                              pricing_model=PricingCostModel(billing_rate=150, milestones=[dict(milestone="M1", scope="Pilot", hours=20, estimate=3000)]))
        with pytest.raises(OperationalError):
            pws._finalize_client_facing_draft(draft, client, ProposalWriterRequest(), proposal=proposal, session=session)


def test_hermes_health_route_has_a_session(monkeypatch):
    """The route resolves the default profile with the request's session: the request session holds a writer config
    the module engine does not."""
    from app.main import app

    engine = _engine()
    with Session(engine) as seed:
        _writer_config(seed, "ceo")

    def request_session():
        with Session(engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, db.get_session, request_session)
    response = TestClient(app).get("/api/v1/llm/hermes/health")
    assert response.status_code == 200
    assert response.json()["default_profile"] == "ceo"


def test_no_module_engine_session_in_request_code():
    for name in ("proposal_writer_service.py", "company_profile.py"):
        assert "Session(engine)" not in (SERVICES / name).read_text(), name
