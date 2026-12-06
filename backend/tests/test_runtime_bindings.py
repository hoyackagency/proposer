"""Every background entry point that calls Hermes for a proposal binds it (staging plan 4), so in runtime-gateway mode
the call goes to the proposal owner's runtime; caller probes bind the caller's own membership."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlmodel import Session, SQLModel

from app.models import AgentRun, Client, Proposal
from app.models.write_job import WriteJob
from app.services import runtime_resolver


@pytest.fixture
def engine(tmp_path, monkeypatch):
    import app.core.db as db

    item = db.make_engine(f"sqlite:///{tmp_path / 'bind.db'}")
    SQLModel.metadata.create_all(item)
    monkeypatch.setattr(db, "engine", item)
    yield item
    item.dispose()


@pytest.fixture
def proposal(engine):
    with Session(engine, expire_on_commit=False) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        item = Proposal(client_id=client.id, title="P")
        session.add(item)
        session.commit()
        return item


def test_write_job_runs_bound_to_its_proposal(engine, proposal, monkeypatch):
    from app.services import write_jobs

    seen = []

    def write(session, proposal_id, kind, payload, **kwargs):
        seen.append(runtime_resolver.current_binding())
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(write_jobs, "run_write", write)
    with Session(engine) as session:
        job = WriteJob(proposal_id=proposal.id, kind="write_proposal", payload_json="{}", status="running")
        session.add(job)
        session.commit()
        job_id = job.id
    write_jobs.execute(engine, job_id)
    assert seen == [runtime_resolver.Binding(proposal_id=proposal.id)]
    assert runtime_resolver.current_binding() is None


def test_identity_scope_also_binds_the_runtime(engine, proposal):
    from app.services import identity

    with identity.bound_for_proposal(engine, proposal.id):
        assert runtime_resolver.current_binding() == runtime_resolver.Binding(proposal_id=proposal.id)
    assert runtime_resolver.current_binding() is None


def test_review_panel_is_bound_to_its_proposal(monkeypatch):
    from app.services.adversarial import worker

    panel_id, proposal_id = uuid4(), uuid4()
    seen = []

    class FakeSession:
        def __init__(self, engine):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, model, key):
            return SimpleNamespace(proposal_id=proposal_id)

    monkeypatch.setattr(worker, "Session", FakeSession)
    monkeypatch.setattr(worker, "_process_panel", lambda *a: seen.append(runtime_resolver.current_binding()))
    worker.process_panel(object(), panel_id)
    assert seen == [runtime_resolver.Binding(proposal_id=proposal_id)]


def test_layout_job_is_bound_to_its_proposal(monkeypatch):
    from app.services.layout import editor

    seen, proposal_id = [], uuid4()
    monkeypatch.setattr(editor, "_process_bound", lambda *a: seen.append(runtime_resolver.current_binding()) or True)
    assert editor._process(object(), uuid4(), proposal_id) is True
    assert seen == [runtime_resolver.Binding(proposal_id=proposal_id)]


def test_bind_caller_binds_the_signed_in_member():
    org, member = uuid4(), uuid4()
    request = SimpleNamespace(state=SimpleNamespace(principal=SimpleNamespace(organization_id=org), membership_id=member))
    with runtime_resolver.bind_caller(request):
        assert runtime_resolver.current_binding() == runtime_resolver.Binding(organization_id=org, membership_id=member)
    anonymous = SimpleNamespace(state=SimpleNamespace())
    with runtime_resolver.bind_caller(anonymous):
        assert runtime_resolver.current_binding() is None


def test_app_installs_the_proposal_binding_middleware():
    from app.main import app

    assert any(m.cls is runtime_resolver.ProposalBindingMiddleware for m in app.user_middleware)
