"""Gov, Planning and Thunderstaff rebuild run.input_json at completion; the definition snapshot id must survive into
that very commit (the one where the review outbox queues the ReviewDispatch), not only a later backstop commit."""

import json
from uuid import uuid4

import pytest
from pydantic import BaseModel
from sqlalchemy import event
from sqlmodel import Session, SQLModel, select

import app.core.db as db
import app.services.gov_writer_service as gov
import app.services.planning_writer_service as planning
import app.services.proposal_writer_service as pws
import app.services.thunderstaff_writer_service as thunderstaff
from app.models import AgentRun, Client, Proposal
from app.models.adversarial import ReviewDispatch
from app.schemas.proposal_writer import ProposalWriterRequest

SNAPSHOT = str(uuid4())


@pytest.fixture
def setup(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'carry.db'}")
    SQLModel.metadata.create_all(engine)
    session = Session(engine)
    client = Client(company_name="Golden Co", billing_rate=150)
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Pilot")
    session.add(proposal)
    session.commit()
    run = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="running", model_used="pending",
                   output_json="{}", input_json=json.dumps({"status": "running", "definition_snapshot_id": SNAPSHOT}))
    session.add(run)
    session.commit()
    flushed: list[dict] = []  # input_json of the run at every flush that completes it

    def capture(flush_session, *_):
        for obj in flush_session.new.union(flush_session.dirty):
            if isinstance(obj, AgentRun) and obj.id == run.id and obj.completed_at is not None:
                flushed.append(json.loads(obj.input_json))

    event.listen(session, "before_flush", capture)
    yield session, client, proposal, run, flushed
    session.close()
    engine.dispose()


class _Draft(BaseModel):
    body: str = "synthetic draft"


def test_thunderstaff_completion_commit_carries_the_snapshot(setup, monkeypatch) -> None:
    session, client, proposal, run, flushed = setup
    monkeypatch.setattr(thunderstaff, "_stage_one", lambda *a, **k: {})
    monkeypatch.setattr(thunderstaff, "build_draft", lambda *a, **k: _Draft())
    monkeypatch.setattr(thunderstaff, "campaign_defaults", lambda campaigns: {})
    thunderstaff.run_thunderstaff_writer(
        session=session, proposal=proposal, client=client, qa_records=[], campaigns=[],
        request=ProposalWriterRequest(), run=run, context="ctx", payment_terms="Net 30",
        resolve_llm=lambda request: {"model_used": "m", "model_string": "m", "hermes_profile": "writer"},
        configure_env=lambda *a, **k: None, extract_json=lambda raw: {},
    )
    assert run.status == "completed"
    assert flushed and all(item.get("definition_snapshot_id") == SNAPSHOT for item in flushed)
    # The review was queued in that same completion commit, with the snapshot already recorded.
    assert session.exec(select(ReviewDispatch).where(ReviewDispatch.writer_run_id == run.id)).first() is not None


def test_planning_completion_commit_carries_the_snapshot(setup, monkeypatch) -> None:
    session, client, proposal, run, flushed = setup

    def boom(*args, **kwargs):
        raise RuntimeError("synthetic gateway failure")

    monkeypatch.setattr(pws, "_resolve_llm_config", boom)
    planning.run_planning_writer(session=session, proposal=proposal, client=client, qa_records=[], campaigns=[],
                                 pricing=None, request=ProposalWriterRequest(engagement_kind="audit"), run=run)
    assert run.status == "failed"
    assert flushed and all(item.get("definition_snapshot_id") == SNAPSHOT for item in flushed)
    assert json.loads(run.input_json)["variant"] == "planning_fixed"


def test_gov_every_input_commit_carries_the_snapshot(setup, monkeypatch) -> None:
    session, client, proposal, run, flushed = setup
    recorded: list[dict] = []

    def capture_all(flush_session, *_):
        for obj in flush_session.dirty:
            if isinstance(obj, AgentRun) and obj.id == run.id:
                recorded.append(json.loads(obj.input_json))

    event.listen(session, "before_flush", capture_all)
    monkeypatch.setattr(gov, "_evidence", lambda *a, **k: {"synthetic": True})
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *a, **k: {"hermes_profile": "writer", "model_used": "m"})
    monkeypatch.setattr(pws, "_llm_model_used", lambda config: "m")

    def boom(*args, **kwargs):
        raise RuntimeError("synthetic pricing failure")

    monkeypatch.setattr(gov, "_price", boom)
    with pytest.raises(RuntimeError):
        gov.run_gov_writer(session, proposal, client, [], [], None, ProposalWriterRequest(), run)
    assert flushed and recorded
    assert all(item.get("definition_snapshot_id") == SNAPSHOT for item in recorded)
    assert json.loads(run.input_json)["template_key"] == "gov"


def test_no_snapshot_means_no_key() -> None:
    run = AgentRun(proposal_id=uuid4(), agent_name="proposal_writer", input_json=json.dumps({"status": "running"}))
    assert "definition_snapshot_id" not in pws.with_definition_snapshot(run, {"a": 1})
