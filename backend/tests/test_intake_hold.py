"""The Proposer intake hold (10-20, Test 4): while spine's `northstar_runtime.proposer_intake_held()` is true (a fleet or
release restart of the shared hops is about to happen), the write claim and the review worker start nothing, and a
queued write reads held "gateway restart pending". Where the function does not exist (no northstar_runtime schema, as
in these SQLite tests and a local database), the hold reads false without breaking the caller's transaction."""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import text
from sqlmodel import Session

from app.models import Client
from app.services import intake_hold
from tests.test_write_jobs import _job, _proposal, engine  # noqa: F401


@pytest.fixture
def held_on(monkeypatch):
    """The hold function answering true (SQLite has no schema-qualified functions)."""
    monkeypatch.setattr(intake_hold, "HELD_SQL", text("SELECT 1"))


def test_a_missing_function_reads_false_and_keeps_the_transaction(engine):
    with Session(engine) as session:
        session.add(Client(company_name="Pending Co"))
        session.flush()
        assert intake_hold.held(session) is False
        session.commit()  # the failed probe ran in a savepoint; the outer transaction still commits
    with Session(engine) as session:
        assert session.exec(text("SELECT count(*) FROM client WHERE company_name = 'Pending Co'")).one()[0] == 1
    assert intake_hold.held_engine(engine) is False


def test_the_claim_starts_nothing_while_held(engine, held_on):
    from app.services import write_jobs

    proposal = _proposal(engine)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", {}).id
    assert write_jobs.claim_next(engine, 1) is None
    assert _job(engine, job_id).status == "queued"


def test_a_queued_write_reads_held_gateway_restart_pending(engine, held_on):
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    proposal = _proposal(engine)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", {}).id
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        assert write_jobs.held(job) == "gateway restart pending" == intake_hold.HELD


def test_a_rotation_keeps_its_own_reason(engine, held_on, monkeypatch):
    from app.models.write_job import WriteJob
    from app.services import model_rotation, write_jobs

    monkeypatch.setattr(model_rotation, "rotation_pending", lambda: True)
    proposal = _proposal(engine)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", {}).id
    with Session(engine) as session:
        assert write_jobs.held(session.get(WriteJob, job_id)) == model_rotation.HELD


def test_not_held_reads_none_and_the_claim_proceeds(engine):
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    proposal = _proposal(engine)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", {}).id
    with Session(engine) as session:
        assert write_jobs.held(session.get(WriteJob, job_id)) is None
    assert write_jobs.claim_next(engine, 1) == job_id


def test_the_write_worker_logs_the_hold_once(engine, monkeypatch, caplog):
    import logging

    from app.services import write_jobs

    state = {"held": True, "checks": 0}

    def held(_engine):
        state["checks"] += 1
        return state["held"]

    monkeypatch.setattr(intake_hold, "held_engine", held)
    monkeypatch.setattr(write_jobs, "claim_next", lambda *a, **k: None)
    caplog.set_level(logging.INFO, logger=write_jobs.LOG.name)
    stop = threading.Event()
    loop = threading.Thread(target=write_jobs.run_write_worker, args=(engine, stop), kwargs={"poll_seconds": 0},
                            daemon=True)
    loop.start()
    try:
        _wait(lambda: state["checks"] >= 5)
        state["held"] = False
        target = state["checks"] + 5
        _wait(lambda: state["checks"] >= target)
    finally:
        stop.set()
        loop.join(timeout=10)
    starts = [r for r in caplog.records if "holding new work: a gateway restart is pending" in r.getMessage()]
    ends = [r for r in caplog.records if "gateway restart hold ended" in r.getMessage()]
    assert len(starts) == 1 and len(ends) == 1


def test_the_review_worker_reads_the_hold(engine, held_on):
    from app.services.adversarial import worker

    assert worker._intake_held(engine) is True


def _wait(condition, timeout=10.0):
    import time

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met")
