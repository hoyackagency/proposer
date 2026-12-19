"""A background write whose Hermes call was cut in transit is requeued once instead of producing a fallback draft
(10-20, diagnosis fix 4). A rolling restart of LiteLLM or the runtime gateway answers 500 (a lost Hermes pod 502) with no
usage; the requeued job waits WriteJob.not_before, keeps its priority and place, and adds no generation usage. A second
interruption, a gateway failure flag, a 500 that reports usage and every synchronous write fall back as before."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

import app.services.proposal_writer_service as pws
from app.models import AgentRun
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import hermes_client
from tests.test_exhibits_writer import FAKE_LLM, FIXED_SETTINGS, seed  # noqa: F401  (writer fixtures)
from tests.test_exhibits_writer import session as writer_session  # noqa: F401
from tests.test_write_jobs import _job, _proposal, engine  # noqa: F401

INTERRUPTED = "The connection to Hermes was interrupted (HTTP 500)."


def interrupted() -> hermes_client.HermesTransportInterrupted:
    return hermes_client.HermesTransportInterrupted(INTERRUPTED)


def _raise(exc):
    def writer_tasks(*args, **kwargs):
        raise exc

    return writer_tasks


# -- the writer (Tests 2 and 3, writer half) --------------------------------------------------------------------------

def test_an_interrupted_background_write_raises_the_requeue_signal_and_writes_no_fallback(writer_session, monkeypatch):
    monkeypatch.setattr(pws, "_run_writer_tasks", _raise(interrupted()))
    proposal = seed(writer_session)
    with pytest.raises(pws.TransportRequeue) as e:
        pws.run_proposal_writer(writer_session, proposal.id, ProposalWriterRequest(), requeue_on_interrupt=True)
    assert str(e.value) == INTERRUPTED
    runs = writer_session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).all()
    assert [(r.status, r.error_message) for r in runs] == [("failed", INTERRUPTED)]
    assert all(r.model_used != "deterministic-fallback" for r in runs)
    assert all(r.output_json in (None, "", "{}") for r in runs)  # no draft


@pytest.mark.parametrize("exc, requeue", [
    (interrupted(), False),  # the second interruption of a job, and every synchronous write
    (hermes_client.HermesError("The gateway gave up on this call: x", outcome="gateway_error"), True),
    (hermes_client.HermesError("Hermes returned HTTP 500.", outcome="http_error"), True),  # a 500 with usage
], ids=["second-interruption", "gateway-failure-flag", "500-with-usage"])
def test_everything_else_falls_back_as_before(writer_session, monkeypatch, exc, requeue):
    monkeypatch.setattr(pws, "_run_writer_tasks", _raise(exc))
    proposal = seed(writer_session)
    run = pws.run_proposal_writer(writer_session, proposal.id, ProposalWriterRequest(), requeue_on_interrupt=requeue)
    assert (run.status, run.model_used) == ("fallback", "deterministic-fallback")
    assert run.error_message == str(exc)


# -- the job (Tests 2 and 3, queue half) ------------------------------------------------------------------------------

@pytest.fixture
def requeue_writer(monkeypatch):
    """The writer replaced: interrupted while asked to requeue, else a completed run. Records each call's flag."""
    seen: list[bool] = []

    def writer(session, proposal_id, request, *, on_run_created=None, requeue_on_interrupt=False, **kwargs):
        seen.append(requeue_on_interrupt)
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="running")
        session.add(run)
        session.commit()
        session.refresh(run)
        if on_run_created:
            on_run_created(run)
        if requeue_on_interrupt:
            run.status, run.error_message = "failed", INTERRUPTED
            session.add(run)
            session.commit()
            raise pws.TransportRequeue(INTERRUPTED)
        run.status = "completed"
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(pws, "run_proposal_writer", writer)
    return seen


def _usage_records(monkeypatch):
    from app.services import generation_usage

    recorded = []
    real = generation_usage.record
    monkeypatch.setattr(generation_usage, "record", lambda bind, run, **kw: recorded.append(run.id) or real(bind, run, **kw))
    return recorded


def test_an_interrupted_job_is_requeued_once_and_waits_its_not_before(engine, requeue_writer, monkeypatch, caplog):
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    usage = _usage_records(monkeypatch)
    proposal = _proposal(engine)
    with Session(engine) as session:
        job = write_jobs.enqueue(session, proposal.id, "write_proposal", {})
        job_id, created = job.id, job.created_at
        job.priority = 1
        session.add(job)
        session.commit()
    before = datetime.now(timezone.utc)
    with caplog.at_level("INFO"):
        write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    queued = _job(engine, job_id)
    assert (queued.status, queued.requeues, queued.priority) == ("queued", 1, 1)
    assert queued.created_at == created and queued.started_at is None and queued.error is None
    not_before = queued.not_before if queued.not_before.tzinfo else queued.not_before.replace(tzinfo=timezone.utc)
    assert not_before >= before + timedelta(seconds=60)
    assert "write_job.transport_requeue" in caplog.text
    assert usage == []  # no generation counted for the cut attempt
    assert write_jobs.claim_next(engine, 1) is None  # skipped until not_before
    with Session(engine) as session:
        row = session.get(WriteJob, job_id)
        row.not_before = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.add(row)
        session.commit()
    assert write_jobs.claim_next(engine, 1) == job_id
    write_jobs.execute(engine, job_id)
    done = _job(engine, job_id)
    assert done.status == "completed" and requeue_writer == [True, False]  # the second attempt falls back if cut


def test_a_requeued_job_keeps_its_place_behind_nothing_newer(engine, requeue_writer):
    """The claim order stays priority, then created_at: a job queued later does not jump ahead once not_before passed."""
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    first, second = _proposal(engine, "A"), _proposal(engine, "B")
    with Session(engine) as session:
        a = write_jobs.enqueue(session, first.id, "write_proposal", {}).id
    write_jobs.execute(engine, write_jobs.claim_next(engine, 1))  # interrupted -> requeued
    with Session(engine) as session:
        b = write_jobs.enqueue(session, second.id, "write_proposal", {}).id
        row = session.get(WriteJob, a)
        row.not_before = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.add(row)
        session.commit()
    assert write_jobs.claim_next(engine, 2) == a
    assert write_jobs.claim_next(engine, 2) == b


def test_a_synchronous_write_is_not_asked_to_requeue(engine, requeue_writer):
    from app.services import write_jobs

    proposal = _proposal(engine)
    with Session(engine) as session:
        run = write_jobs.run_write(session, proposal.id, "write_proposal", {})
    assert run.status == "completed" and requeue_writer == [False]


def test_migration_0038_only_adds_columns():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0038_write_job_requeue.py"
    spec = importlib.util.spec_from_file_location("m0038", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (module.revision, module.down_revision) == ("0038", "0037")
    source = path.read_text()
    upgrade = source[source.index("def upgrade"):source.index("def downgrade")]
    assert upgrade.count("op.add_column") == 2
    for forbidden in ("drop_", "alter_column", "execute(", "rename"):
        assert forbidden not in upgrade


def test_the_model_carries_requeues_and_not_before(engine):
    from sqlalchemy import inspect

    columns = {c["name"]: c for c in inspect(engine).get_columns("write_job")}
    assert "requeues" in columns and "not_before" in columns
    assert columns["not_before"]["nullable"] is True and columns["requeues"]["nullable"] is False


def test_payload_unchanged_by_a_requeue(engine, requeue_writer):
    from app.services import write_jobs

    proposal = _proposal(engine)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", {"note": "keep"}).id
    write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    assert json.loads(_job(engine, job_id).payload_json) == {"note": "keep"}
