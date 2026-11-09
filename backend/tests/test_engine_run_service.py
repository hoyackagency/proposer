# backend/tests/test_engine_run_service.py
import json
from decimal import Decimal

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

from app.core.db import make_engine
from app.models import Client, Proposal
from app.models.engine_run import EngineRun
from app.schemas.company_profile import CompanyProfile
from app.schemas.payment_terms import PaymentTerms
from app.services import company_profile
from app.services.engine_runs import service
from tests.engine_run_fixtures import synthetic_input


@pytest.fixture
def db():
    engine = make_engine("sqlite://", poolclass=StaticPool)  # foreign keys on: a proposal delete cascades (WS15)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Acme build", upwork_safe=True,
                            payment_terms_json=PaymentTerms(type="upwork_escrow", advance_percent=25).model_dump_json())
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        yield session, proposal


def test_create_run_stamps_commercial_settings_and_versions(db) -> None:
    session, proposal = db
    company_profile.save_profile(session, CompanyProfile(upwork_fee_percent=12, rate_floor=180))
    run = service.create_run(session, proposal.id, synthetic_input())
    stamped = run.inputs["commercial"]
    assert stamped == {"upwork_safe": True, "upwork_fee_percent": "12", "rate_floor": "180", "advance_percent": "25"}
    assert run.status == "complete" and run.adopted is False
    versions = json.loads(run.versions_json)
    assert versions["engine"] == service.ENGINE_VERSION and len(versions["constants_sha256"]) == 64


def test_failed_runs_are_stored_too(db) -> None:
    session, proposal = db
    data = synthetic_input()
    trimmed = [c for c in data.classifications[0] if c.item_id != "EP-R-001-1"]
    run = service.create_run(session, proposal.id, data.model_copy(update={"classifications": [trimmed] * 3}))
    assert run.status == "needs_review" and session.get(EngineRun, run.id) is not None
    with pytest.raises(ValueError, match="complete"):
        service.adopt(session, proposal.id, run.id)


def test_adopt_keeps_one_adopted_run(db) -> None:
    session, proposal = db
    first = service.create_run(session, proposal.id, synthetic_input())
    second = service.create_run(session, proposal.id, synthetic_input())
    service.adopt(session, proposal.id, first.id)
    service.adopt(session, proposal.id, second.id)
    adopted = [r.id for r in session.exec(select(EngineRun).where(EngineRun.proposal_id == proposal.id)).all() if r.adopted]
    assert adopted == [second.id]


def test_offer_requires_an_adopted_run_and_a_priced_row(db) -> None:
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    with pytest.raises(ValueError, match="adopted"):
        service.set_offer(session, proposal.id, run.id, "R1@30")
    service.adopt(session, proposal.id, run.id)
    with pytest.raises(ValueError, match="R9@30"):
        service.set_offer(session, proposal.id, run.id, "R9@30")
    offer = service.set_offer(session, proposal.id, run.id, "R1@30")
    assert offer == {"run_id": str(run.id), "row_id": "R1@30"}
    session.refresh(proposal)
    assert proposal.engine_offer == offer


def test_adopting_another_run_clears_a_stale_offer(db) -> None:
    session, proposal = db
    first = service.create_run(session, proposal.id, synthetic_input())
    service.adopt(session, proposal.id, first.id)
    service.set_offer(session, proposal.id, first.id, "R1@30")
    second = service.create_run(session, proposal.id, synthetic_input())
    service.adopt(session, proposal.id, second.id)
    session.refresh(proposal)
    assert proposal.engine_offer is None


def test_client_view_and_summary(db) -> None:
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    view = service.client_view(run)
    assert view["priced_percentile"] == 70 and "rows" not in view
    summary = service.summary(run)
    assert summary["status"] == "complete" and Decimal(summary["p70_hours"]) > 0 and summary["adopted"] is False
    assert summary["scenario_only"] is False


def test_unknown_proposal_or_run(db) -> None:
    session, proposal = db
    from uuid import uuid4

    with pytest.raises(LookupError):
        service.create_run(session, uuid4(), synthetic_input())
    with pytest.raises(LookupError):
        service.adopt(session, proposal.id, uuid4())


def test_deleting_a_proposal_removes_its_engine_runs(db) -> None:
    session, proposal = db
    service.create_run(session, proposal.id, synthetic_input())
    from app.api.routes.proposals import delete_proposal

    delete_proposal(proposal.id, session)
    assert session.exec(select(EngineRun)).all() == []


def test_set_offer_queues_a_kit(db, monkeypatch) -> None:
    from app.services.layout import editor
    session, proposal = db
    calls = []
    monkeypatch.setattr(editor, "try_enqueue", lambda s, pid, *, reason: calls.append((pid, reason)))
    run = service.create_run(session, proposal.id, synthetic_input())
    service.adopt(session, proposal.id, run.id)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    assert calls == [(proposal.id, "offer_changed")]


def test_set_offer_without_a_draft_still_sets_the_offer(db) -> None:
    from app.models import AgentRun
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    service.adopt(session, proposal.id, run.id)
    assert service.set_offer(session, proposal.id, run.id, "R1@30") == {"run_id": str(run.id), "row_id": "R1@30"}
    assert session.exec(select(AgentRun).where(AgentRun.agent_name == "layout_editor")).all() == []   # no draft: refused quietly
