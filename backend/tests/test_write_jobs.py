"""Background writes (spec B1): a write queued as a job, run by the write worker under the pipeline cap.

The synchronous routes stay as they were; ``?background=true`` queues the same work (app.services.write_jobs.run_write)
and answers 202 at once. A restart leaves an interrupted job, and its writer run, failed with one clear message.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select

from app.models import AgentRun, Client, LlmCall, Proposal

INTERRUPTED = "Interrupted by a restart; submit the write again"
BUSY = "a write is already queued or running for this proposal"
JOB_FIELDS = {"id", "proposal_id", "kind", "status", "agent_run_id", "error", "created_at", "started_at", "finished_at",
              "held"}


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A file database: the worker's job threads open their own connections, which one in-memory connection can't."""
    import app.core.db as db

    item = db.make_engine(f"sqlite:///{tmp_path / 'writes.db'}")
    SQLModel.metadata.create_all(item)
    monkeypatch.setattr(db, "engine", item)
    yield item
    item.dispose()


@pytest.fixture
def api(engine):
    from app.api.deps import get_session
    from app.main import app

    def session():
        with Session(engine) as item:
            yield item

    app.dependency_overrides[get_session] = session
    yield TestClient(app)
    app.dependency_overrides.pop(get_session, None)


def _proposal(engine, title="Acme portal"):
    with Session(engine, expire_on_commit=False) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        item = Proposal(client_id=client.id, title=title)
        session.add(item)
        session.commit()
        return item


@pytest.fixture
def proposal(engine):
    return _proposal(engine)


@pytest.fixture
def fake_writer(monkeypatch):
    """run_write replaced by a writer that saves a completed run at once and records what it was asked."""
    from app.services import write_jobs

    calls = []

    def write(session, proposal_id, kind, payload, **kwargs):
        calls.append((proposal_id, kind, payload))
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(write_jobs, "run_write", write)
    return calls


def _job(engine, job_id):
    from app.models.write_job import WriteJob

    with Session(engine) as session:
        return session.get(WriteJob, job_id)


# --- Step 1 tests (brief) --------------------------------------------------------------------------------------------

def test_background_write_returns_202_then_completes(api, engine, proposal, fake_writer):
    from uuid import UUID

    from app.services import write_jobs

    posted = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-from-input?background=true",
                      json={"input_text": "Notes from the call.", "force_llm": True})
    assert posted.status_code == 202, posted.text
    body = posted.json()
    assert set(body) == JOB_FIELDS
    assert (body["status"], body["kind"], body["proposal_id"]) == ("queued", "write_from_input", str(proposal.id))
    assert body["agent_run_id"] is None and body["started_at"] is None and fake_writer == []

    job_id = UUID(body["id"])
    assert write_jobs.claim_next(engine, 1) == job_id
    assert api.get(f"/api/v1/proposals/{proposal.id}/agents/write-jobs/{job_id}").json()["status"] == "running"
    write_jobs.execute(engine, job_id)

    done = api.get(f"/api/v1/proposals/{proposal.id}/agents/write-jobs/{job_id}").json()
    assert done["status"] == "completed" and done["error"] is None
    assert done["started_at"] and done["finished_at"]
    [(proposal_id, kind, payload)] = fake_writer
    assert (proposal_id, kind) == (proposal.id, "write_from_input")
    assert payload["input_text"] == "Notes from the call." and payload["force_llm"] is True
    with Session(engine) as session:
        run = session.get(AgentRun, UUID(done["agent_run_id"]))
    assert run is not None and run.proposal_id == proposal.id

    # write-proposal queues the same way, with its own kind; an absent body is an empty payload.
    second = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true")
    assert second.status_code == 202 and second.json()["kind"] == "write_proposal"
    write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    assert fake_writer[1][1:] == ("write_proposal", {})


def test_write_job_route_is_404_for_an_unknown_or_foreign_job(api, engine, proposal, fake_writer):
    other = _proposal(engine, title="Other")
    job = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true", json={}).json()
    assert api.get(f"/api/v1/proposals/{proposal.id}/agents/write-jobs/{uuid4()}").status_code == 404
    assert api.get(f"/api/v1/proposals/{other.id}/agents/write-jobs/{job['id']}").status_code == 404
    assert api.post(f"/api/v1/proposals/{uuid4()}/agents/write-proposal?background=true").status_code == 404


def test_second_write_same_proposal_409(api, engine, proposal, fake_writer):
    """Review Focus 3: one write at a time per proposal, whether the first is queued or running."""
    from app.services import write_jobs

    url = f"/api/v1/proposals/{proposal.id}/agents/write-from-input?background=true"
    first = api.post(url, json={"input_text": "one"})
    assert first.status_code == 202
    queued = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true", json={})
    assert queued.status_code == 409 and queued.json()["detail"] == BUSY

    job_id = write_jobs.claim_next(engine, 1)
    running = api.post(url, json={"input_text": "two"})
    assert running.status_code == 409 and running.json()["detail"] == BUSY

    write_jobs.execute(engine, job_id)
    assert api.post(url, json={"input_text": "three"}).status_code == 202  # a finished write frees the proposal
    other = _proposal(engine, title="Other")
    assert api.post(f"/api/v1/proposals/{other.id}/agents/write-proposal?background=true").status_code == 202


def test_enqueue_refuses_a_duplicate_even_past_the_check(engine, proposal):
    """The database holds the rule too (a partial unique index), so two racing requests can't both queue."""
    from sqlalchemy.exc import IntegrityError

    from app.models.write_job import WriteJob
    from app.services import write_jobs

    with Session(engine) as session:
        write_jobs.enqueue(session, proposal.id, "write_proposal", {})
        with pytest.raises(write_jobs.WriteBusy, match=f"^{BUSY}$"):
            write_jobs.enqueue(session, proposal.id, "write_proposal", {})
        session.add(WriteJob(proposal_id=proposal.id, kind="write_proposal", payload_json="{}", status="running"))
        with pytest.raises(IntegrityError):
            session.commit()


def test_cap_limits_running_jobs(engine, monkeypatch):
    """Cap 2 with 3 queued: the worker runs two and the third waits until one finishes."""
    from app.core.config import get_settings
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    release = threading.Event()
    started = []

    def slow(session, proposal_id, kind, payload, **kwargs):
        started.append(proposal_id)
        assert release.wait(20)
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(write_jobs, "run_write", slow)
    monkeypatch.setattr(get_settings(), "pipeline_concurrency", 2)
    proposals = [_proposal(engine, title=f"P{n}") for n in range(3)]
    with Session(engine) as session:
        for item in proposals:
            write_jobs.enqueue(session, item.id, "write_proposal", {})
            time.sleep(0.01)  # distinct created_at, so the oldest-first order is observable

    def statuses():
        with Session(engine) as session:
            return sorted(job.status for job in session.exec(select(WriteJob)))

    stop = threading.Event()
    worker = threading.Thread(target=write_jobs.run_write_worker, args=(engine, stop),
                              kwargs={"poll_seconds": 0.05}, daemon=True)
    worker.start()
    try:
        _wait(lambda: len(started) == 2)
        time.sleep(0.3)  # several more polls: none of them may start the third
        assert statuses() == ["queued", "running", "running"] and len(started) == 2
        assert started == [proposals[0].id, proposals[1].id]
        assert write_jobs.claim_next(engine, 2) is None
        release.set()
        _wait(lambda: statuses() == ["completed"] * 3)
        assert len(started) == 3
    finally:
        release.set()
        stop.set()
        worker.join(timeout=10)


def test_recover_interrupted_marks_job_and_run_failed(engine, proposal):
    """Review Focus 2: a restart leaves the job and its recorded writer run failed, with exactly one message."""
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    other = _proposal(engine, title="Other")
    third = _proposal(engine, title="Third")
    fourth = _proposal(engine, title="Fourth")
    began = datetime.now(timezone.utc) - timedelta(minutes=5)
    with Session(engine, expire_on_commit=False) as session:
        run = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="running", completed_at=None,
                       created_at=began + timedelta(seconds=1))
        # A job whose recorded run already completed: the job completes, the run is left as it is.
        settled_run = AgentRun(proposal_id=other.id, agent_name="proposal_writer", status="completed")
        # A run of a proposal whose job died before the writer saved its row: not the job's, never touched.
        stray = AgentRun(proposal_id=fourth.id, agent_name="proposal_writer", status="running", completed_at=None,
                         created_at=began + timedelta(seconds=2))
        session.add_all([run, settled_run, stray])
        session.commit()
        cut = WriteJob(proposal_id=proposal.id, kind="write_from_input", payload_json="{}", status="running",
                       started_at=began, agent_run_id=run.id)
        known = WriteJob(proposal_id=other.id, kind="write_proposal", payload_json="{}", status="running",
                         started_at=began, agent_run_id=settled_run.id)
        early = WriteJob(proposal_id=fourth.id, kind="write_proposal", payload_json="{}", status="running",
                         started_at=began)
        waiting = WriteJob(proposal_id=third.id, kind="write_proposal", payload_json="{}", status="queued")
        session.add_all([cut, known, early, waiting])
        session.commit()

    assert write_jobs.recover_interrupted(engine) == 3

    with Session(engine) as session:
        cut, known, early, waiting = (session.get(WriteJob, item.id) for item in (cut, known, early, waiting))
        run, settled_run, stray = (session.get(AgentRun, item.id) for item in (run, settled_run, stray))
        assert (cut.status, cut.error) == ("failed", INTERRUPTED) and cut.finished_at is not None
        assert (run.status, run.error_message) == ("failed", INTERRUPTED) and run.completed_at is not None
        assert (known.status, known.error) == ("completed", None) and known.finished_at is not None
        assert settled_run.status == "completed" and settled_run.error_message is None
        assert (early.status, early.error, early.agent_run_id) == ("failed", INTERRUPTED, None)
        assert stray.status == "running"  # no recorded run: nothing to fail, and no guessing
        assert waiting.status == "queued"  # queued work survives a restart and runs when the worker starts
    assert write_jobs.recover_interrupted(engine) == 0


class _Killed(BaseException):
    """Stands in for the process dying mid-write: nothing in execute catches it, so the job is left running."""


def test_recovery_fails_recorded_run_even_when_newer_run_exists(engine, proposal, monkeypatch):
    """A newer completed proposal_writer run (a master revision, an owner edit, an import) landing while the background
    write runs is never mistaken for the job's run: after the restart the recorded running run fails and the newer one
    is untouched."""
    from app.models.write_job import WriteJob
    from app.services import proposal_writer_service as pws
    from app.services import write_jobs

    ids = {}

    def writer(session, proposal_id, request, *, on_run_created=None, **kwargs):
        mine = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="running", completed_at=None)
        session.add(mine)
        session.commit()
        session.refresh(mine)
        if on_run_created is not None:
            on_run_created(mine)
        newer = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed",
                         created_at=datetime.now(timezone.utc) + timedelta(seconds=5))
        session.add(newer)
        session.commit()
        ids.update(mine=mine.id, newer=newer.id)
        raise _Killed()

    monkeypatch.setattr(pws, "run_proposal_writer", writer)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_from_input", {"input_text": "n"}).id
    with pytest.raises(_Killed):
        write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    assert _job(engine, job_id).status == "running"

    assert write_jobs.recover_interrupted(engine) == 1
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        mine, newer = session.get(AgentRun, ids["mine"]), session.get(AgentRun, ids["newer"])
        assert (job.status, job.error, job.agent_run_id) == ("failed", INTERRUPTED, mine.id)
        assert (mine.status, mine.error_message) == ("failed", INTERRUPTED)
        assert (newer.status, newer.error_message) == ("completed", None)


def test_the_run_id_is_recorded_when_the_writer_saves_its_run(engine, proposal, monkeypatch):
    """execute hands the writer on_run_created; the job carries the run id while the writer is still working, and a
    failure afterwards keeps exactly that id."""
    from app.services import proposal_writer_service as pws
    from app.services import write_jobs

    seen = {}

    def writer(session, proposal_id, request, *, on_run_created=None, **kwargs):
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="running", completed_at=None)
        session.add(run)
        session.commit()
        session.refresh(run)
        on_run_created(run)
        seen["during"] = _job(engine, job_id).agent_run_id
        seen["run"] = run.id
        newer = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(newer)
        session.commit()
        raise RuntimeError("the gateway went away")

    monkeypatch.setattr(pws, "run_proposal_writer", writer)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", {}).id
    write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    failed = _job(engine, job_id)
    assert seen["during"] == seen["run"] == failed.agent_run_id
    assert failed.status == "failed" and failed.error == "Proposal writer failed: the gateway went away"


def test_a_failing_run_created_callback_fails_the_run(engine, proposal, monkeypatch):
    """The real writer: a callback that can't record the run id marks the run failed and stops before any model call."""
    from app.services import proposal_writer_service as pws

    def broken(run):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(pws, "_write_run", lambda *args, **kwargs: pytest.fail("the writer must not run"))
    with Session(engine) as session:
        with pytest.raises(RuntimeError, match="database unavailable"):
            pws.run_proposal_writer(session, proposal.id, None, on_run_created=broken)
        [run] = session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).all()
        assert run.status == "failed" and "database unavailable" in run.error_message and run.completed_at


def test_dead_thread_job_is_failed_and_slot_freed(engine, monkeypatch):
    """A job thread that ends without settling its job (it died) is failed by the worker, freeing its cap slot."""
    from app.core.config import get_settings
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    ran = []
    monkeypatch.setattr(write_jobs, "execute", lambda engine, job_id: ran.append(job_id))  # returns, job still running
    monkeypatch.setattr(get_settings(), "pipeline_concurrency", 1)
    proposals = [_proposal(engine, title=f"P{n}") for n in range(2)]
    with Session(engine) as session:
        ids = []
        for item in proposals:
            ids.append(write_jobs.enqueue(session, item.id, "write_proposal", {}).id)
            time.sleep(0.01)

    stop = threading.Event()
    worker = threading.Thread(target=write_jobs.run_write_worker, args=(engine, stop),
                              kwargs={"poll_seconds": 0.05}, daemon=True)
    worker.start()
    try:
        _wait(lambda: all(_job(engine, job_id).status == "failed" for job_id in ids))
    finally:
        stop.set()
        worker.join(timeout=10)
    assert ran == ids  # the second ran only after the first's slot was freed
    for job_id in ids:
        job = _job(engine, job_id)
        assert (job.status, job.error) == ("failed", STOPPED) and job.finished_at is not None
    with Session(engine) as session:
        assert session.exec(select(WriteJob).where(WriteJob.status == "running")).all() == []


def test_finish_retries_a_transient_failure(engine, proposal, monkeypatch):
    from app.services import write_jobs

    monkeypatch.setattr(write_jobs, "FINISH_BACKOFF_SECONDS", (0, 0))
    real = write_jobs._finish_once
    calls = []

    def flaky(*args):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("connection reset")
        return real(*args)

    monkeypatch.setattr(write_jobs, "_finish_once", flaky)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", {}).id
    write_jobs.claim_next(engine, 1)
    write_jobs._finish(engine, job_id, "completed", error=None)
    assert len(calls) == 3 and _job(engine, job_id).status == "completed"


def test_route_to_job_payload_round_trip(api, engine, proposal, monkeypatch):
    """Through the real routes, with only the writer patched: the background job hands the writer the same request
    the synchronous route does."""
    import app.api.routes.agents as routes
    from app.services import proposal_writer_service as pws
    from app.services import write_jobs

    body = {"input_text": "Notes from the call.", "target_budget": 48000, "adversarial_constraints": "No offshore.",
            "hermes_profile": "proposal-writer", "pricing_method": "fixed_price", "force_llm": True,
            "include_exhibits": False, "research_mode": "off", "target_monthly_budget": 25000,
            "start_date": "2027-01-04", "target_date": "2027-04-01", "target_milestone": "Gate 2",
            "blackouts": [{"start": "2026-12-20", "end": "2027-01-02", "label": "Freeze"}], "weekly_hours": 20,
            "engagement_term": {"initial_months": 6, "then": "month_to_month"}, "short_bid": False}
    got = {}

    def writer(name):
        def write(session, proposal_id, request, **kwargs):
            got[name] = (request, sorted(kwargs))
            run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
            session.add(run)
            session.commit()
            session.refresh(run)
            return run
        return write

    monkeypatch.setattr(routes, "run_proposal_writer", writer("sync"))
    monkeypatch.setattr(pws, "run_proposal_writer", writer("background"))
    assert api.post(f"/api/v1/proposals/{proposal.id}/agents/write-from-input", json=body).status_code == 200
    queued = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-from-input?background=true", json=body)
    assert queued.status_code == 202
    write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    from uuid import UUID
    assert _job(engine, UUID(queued.json()["id"])).status == "completed"

    sync, background = got["sync"][0], got["background"][0]
    assert isinstance(background, pws.ProposalWriterRequest)
    assert background.model_dump() == sync.model_dump()
    assert (background.target_budget, background.hermes_profile, background.weekly_hours) == (48000, "proposal-writer", 20)
    # A job's first attempt may requeue a call cut in transit (10-20); a synchronous write never does.
    assert got["sync"][1] == [] and got["background"][1] == ["at_write", "on_run_created", "requeue_on_interrupt"]

    # write-proposal too, body and no body.
    proposal_body = {"force_llm": True, "target_budget": 9000, "start_date": "2027-02-01"}
    assert api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal", json=proposal_body).status_code == 200
    api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true", json=proposal_body)
    write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    assert got["background"][0].model_dump() == got["sync"][0].model_dump()


def test_queued_write_counts_as_in_flight(api, engine, proposal, fake_writer, monkeypatch):
    """Review Focus 1: a write that is only queued already blocks a model rotation, preset apply included."""
    from app.services import model_rotation, write_jobs
    from app.services.llm_in_flight import busy_message

    def never(*args, **kwargs):
        raise AssertionError("a preset must not be queued while a write is in flight")

    monkeypatch.setattr(model_rotation, "submit_preset", never)
    monkeypatch.setattr(model_rotation, "gateway_controllable", lambda: False)
    assert api.get("/api/v1/llm/in-flight").json() == {"in_flight": []}

    assert api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true").status_code == 202
    assert api.get("/api/v1/llm/in-flight").json() == {"in_flight": ["write for Acme portal (queued)"]}
    refused = api.post("/api/v1/llm/model-presets/apply", json={"preset": "low-cost"})
    assert refused.status_code == 409
    assert refused.json()["detail"] == busy_message(["write for Acme portal (queued)"])

    job_id = write_jobs.claim_next(engine, 1)
    assert api.get("/api/v1/llm/in-flight").json() == {"in_flight": ["write for Acme portal (running)"]}
    assert api.post("/api/v1/llm/model-presets/apply", json={"preset": "low-cost"}).status_code == 409
    write_jobs.execute(engine, job_id)
    assert api.get("/api/v1/llm/in-flight").json() == {"in_flight": []}


def test_sync_write_unchanged(api, engine, proposal, monkeypatch):
    """Without background the routes answer as before: the run itself, the same error mapping, and no job row."""
    import app.api.routes.agents as routes
    from app.models.write_job import WriteJob
    from app.services.proposal_writer_service import WriterOutputError

    seen = []

    def writer(session, proposal_id, request, **kwargs):
        seen.append((request, kwargs))
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(routes, "run_proposal_writer", writer)
    done = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-from-input", json={"input_text": "Notes."})
    assert done.status_code == 200 and done.json()["agent_name"] == "proposal_writer"
    assert {"input_json", "output_json", "model_used"} <= set(done.json())  # an AgentRunRead, not a job
    assert seen[0][1] == {} and seen[0][0].hermes_profile is None
    assert api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal").status_code == 200
    assert seen[1][0] is None  # an absent body still reaches the writer as None
    with Session(engine) as session:
        assert session.exec(select(WriteJob)).all() == []
        notes = session.exec(select(routes.QARecord).where(routes.QARecord.proposal_id == proposal.id)).one()
        assert notes.answer == "Notes."

    def answered_without_json(*args, **kwargs):
        raise WriterOutputError("the model did not return JSON")

    def missing(*args, **kwargs):
        raise ValueError("Proposal not found")

    monkeypatch.setattr(routes, "run_proposal_writer", answered_without_json)
    for path, body in (("write-from-input", {"input_text": "n"}), ("write-proposal", {})):
        failed = api.post(f"/api/v1/proposals/{proposal.id}/agents/{path}", json=body)
        assert (failed.status_code, failed.json()["detail"]) == (502, "Proposal writer failed: the model did not return JSON")
    monkeypatch.setattr(routes, "run_proposal_writer", missing)
    gone = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-from-input", json={"input_text": "n"})
    assert (gone.status_code, gone.json()["detail"]) == (404, "Proposal not found")
    snapshot = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-from-input",
                        json={"definition_snapshot_id": str(uuid4())})
    assert (snapshot.status_code, snapshot.json()["detail"]) == (404, "Definition snapshot not found")


def test_sync_write_409_while_background_job_active(api, engine, proposal, fake_writer, monkeypatch):
    """One writer at a time per proposal across both paths: a synchronous write is refused while a background job for
    the proposal is queued or running, and the writer is never called; another proposal is unaffected."""
    import app.api.routes.agents as routes
    from app.services import write_jobs

    def never(*args, **kwargs):
        raise AssertionError("the synchronous writer must not run while a background write is active")

    monkeypatch.setattr(routes, "run_proposal_writer", never)
    assert api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true").status_code == 202
    for state in ("queued", "running"):
        if state == "running":
            job_id = write_jobs.claim_next(engine, 1)
        for path, body in (("write-from-input", {"input_text": "Notes."}), ("write-proposal", {})):
            refused = api.post(f"/api/v1/proposals/{proposal.id}/agents/{path}", json=body)
            assert (refused.status_code, refused.json()) == (409, {"detail": BUSY}), (state, path)
    with Session(engine) as session:
        assert session.exec(select(routes.QARecord).where(routes.QARecord.proposal_id == proposal.id)).all() == []
    write_jobs.execute(engine, job_id)

    def writer(session, proposal_id, request, **kwargs):
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(routes, "run_proposal_writer", writer)
    assert api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal").status_code == 200  # the job finished


def test_enqueue_409_while_sync_writer_running(api, engine, proposal, fake_writer):
    """The other direction: while a proposal_writer run for the proposal is running (a synchronous write in progress),
    a background write is refused; once that run settles it queues."""
    url = f"/api/v1/proposals/{proposal.id}/agents/write-from-input?background=true"
    with Session(engine) as session:
        run = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="running")
        session.add(run)
        session.commit()
        run_id = run.id
    refused = api.post(url, json={"input_text": "Notes."})
    assert (refused.status_code, refused.json()) == (409, {"detail": BUSY})
    with Session(engine) as session:
        from app.models.write_job import WriteJob

        assert session.exec(select(WriteJob)).all() == []
        other = AgentRun(proposal_id=proposal.id, agent_name="layout_editor", status="running")  # not a writer
        session.add(other)
        settled = session.get(AgentRun, run_id)
        settled.status = "completed"
        session.add(settled)
        session.commit()
    assert api.post(url, json={"input_text": "Notes."}).status_code == 202


def test_startup_fails_orphaned_sync_writer_run(engine, proposal):
    """A synchronous write a restart cut leaves its writer run running for good. At startup that run fails with the
    interrupted message, so it no longer blocks background writes; the recorded run of a queued job is left alone, and so
    is a running run of another agent."""
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    with Session(engine) as session:
        orphan = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="running")
        owned = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="running")
        kit = AgentRun(proposal_id=proposal.id, agent_name="layout_editor", status="running")
        session.add_all([orphan, owned, kit])
        session.flush()
        session.add(WriteJob(proposal_id=proposal.id, kind="write_proposal", payload_json="{}", status="queued",
                             agent_run_id=owned.id))
        session.commit()
        ids = orphan.id, owned.id, kit.id
    with Session(engine) as session:
        with pytest.raises(write_jobs.WriteBusy):
            write_jobs.enqueue(session, proposal.id, "write_proposal", {})
    write_jobs.recover_at_startup(engine)
    with Session(engine) as session:
        orphan, owned, kit = (session.get(AgentRun, i) for i in ids)
        assert (orphan.status, orphan.error_message) == ("failed", INTERRUPTED) and orphan.completed_at
        assert owned.status == "running" and owned.error_message is None
        assert kit.status == "running"
        for job in session.exec(select(WriteJob)).all():
            session.delete(job)
        owned.status = "completed"
        session.add(owned)
        session.commit()
        assert write_jobs.enqueue(session, proposal.id, "write_proposal", {}).status == "queued"


# --- the job runner ---------------------------------------------------------------------------------------------------

def test_a_failed_background_write_records_a_redacted_error(engine, proposal, monkeypatch):
    from app.services import write_jobs

    def leaky(session, proposal_id, kind, payload, **kwargs):
        raise RuntimeError("Error code: 401 - Bearer sk-live-secret rejected")

    monkeypatch.setattr(write_jobs, "run_write", leaky)
    with Session(engine) as session:
        job = write_jobs.enqueue(session, proposal.id, "write_proposal", {})
    write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    failed = _job(engine, job.id)
    assert failed.status == "failed" and failed.finished_at is not None
    assert failed.error.startswith("Proposal writer failed:") and "sk-live-secret" not in failed.error


def test_run_write_is_the_route_body(engine, proposal, monkeypatch):
    """The job runs the same body the sync route does: notes saved, the request built, the writer called."""
    from app.services import proposal_writer_service as pws
    from app.services import write_jobs

    seen = []

    def writer(session, proposal_id, request, **kwargs):
        seen.append(request)
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(pws, "run_proposal_writer", writer)
    with Session(engine) as session:
        run = write_jobs.run_write(session, proposal.id, "write_from_input",
                                   {"input_text": "Notes.", "hermes_profile": "proposal-writer", "target_budget": 9000})
        assert run.status == "completed"
        assert (seen[0].hermes_profile, seen[0].target_budget) == ("proposal-writer", 9000)
        assert isinstance(seen[0], pws.ProposalWriterRequest) and not hasattr(seen[0], "input_text")
        write_jobs.run_write(session, proposal.id, "write_proposal", {"force_llm": True})
        assert seen[1].force_llm is True
        with pytest.raises(ValueError):
            write_jobs.run_write(session, proposal.id, "something_else", {})


def test_the_claim_locks_and_skips_on_postgres():
    """The claim is one UPDATE whose oldest-queued subquery locks its job row FOR UPDATE SKIP LOCKED on Postgres."""
    from sqlalchemy.dialects import postgresql

    from app.services import write_jobs

    sql = str(write_jobs.claim_statement(2, datetime.now(timezone.utc), postgres=True)
              .compile(dialect=postgresql.dialect()))
    assert sql.startswith("UPDATE write_job SET") and "FOR UPDATE OF waiting SKIP LOCKED" in sql and "RETURNING" in sql
    assert "count(" in sql.lower()


def test_migration_0013_up_down():
    import importlib.util
    from pathlib import Path

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.pool import StaticPool

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0013_write_jobs.py"
    spec = importlib.util.spec_from_file_location("rev0013", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ("0013", "0012")

    engine = create_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine, tables=[t for name, t in SQLModel.metadata.tables.items() if name != "write_job"])
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        inspector = inspect(connection)
        assert {c["name"] for c in inspector.get_columns("write_job")} == {
            c.name for c in SQLModel.metadata.tables["write_job"].columns} - {
            "membership_id", "priority", "org_concurrency", "requeues", "not_before"}  # 0029, 0037, 0038
        [fk] = inspector.get_foreign_keys("write_job")
        assert (fk["referred_table"], fk["options"].get("ondelete")) == ("proposal", "CASCADE")
        indexes = {index["name"]: index for index in inspector.get_indexes("write_job")}
        assert {"ix_write_job_proposal_id", "ix_write_job_status", "uq_write_job_active_proposal"} <= set(indexes)
        assert indexes["uq_write_job_active_proposal"]["unique"]
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert "write_job" not in inspect(connection).get_table_names()


def test_a_deleted_proposal_takes_its_jobs(engine, proposal):
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", {}).id
        session.delete(session.get(Proposal, proposal.id))
        session.commit()
    assert _job(engine, job_id) is None
    with Session(engine) as session:
        assert session.exec(select(WriteJob)).all() == []


def _wait(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


# --- final review fixes: the rotation hold and the reaper's messages ----------------------------------------------

STOPPED = "The write stopped unexpectedly; submit the write again"


@pytest.fixture
def hermes_dir(tmp_path, monkeypatch):
    """A hermes/ folder with the state folders the host bootstrap creates, as the backend's rotation directory."""
    import shutil
    from pathlib import Path

    from app.services import model_rotation

    repo = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())
    hermes = tmp_path / "repo" / "hermes"
    hermes.mkdir(parents=True)
    shutil.copy(repo / "hermes" / "profiles.yaml", hermes / "profiles.yaml")
    for folder in (hermes / "state", hermes / "state" / "requests", hermes / "state" / "results"):
        folder.mkdir(mode=0o700)
    monkeypatch.setattr(model_rotation, "_directory", lambda: hermes)
    return hermes


def test_no_write_claimed_while_rotation_pending(engine, proposal, hermes_dir):
    """B5: a write queued while a model rotation waits for the host stays queued (enqueue still accepts it) and is
    claimed only once the request has been taken, so it never starts before the gateway restart."""
    from app.services import llm_roles, model_rotation, write_jobs

    rotation = llm_roles.open_hermes_module("rotation")
    request_id = rotation.submit(hermes_dir / "state", {"preset": "standard"})
    assert model_rotation.rotation_pending() is True
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", {}).id

    assert write_jobs.claim_next(engine, 3) is None
    assert _job(engine, job_id).status == "queued"

    (hermes_dir / "state" / "requests" / f"{request_id}.json").unlink()  # the host took it
    assert model_rotation.rotation_pending() is False
    assert write_jobs.claim_next(engine, 3) == job_id


def test_rotation_pending_is_false_without_a_state_folder(tmp_path, monkeypatch):
    from app.services import model_rotation
    from app.services.model_bindings import BindingsError

    monkeypatch.setattr(model_rotation, "_directory", lambda: tmp_path)  # no state/ here
    assert model_rotation.rotation_pending() is False

    def missing():
        raise BindingsError("hermes/profiles.yaml was not found")

    monkeypatch.setattr(model_rotation, "_directory", missing)
    assert model_rotation.rotation_pending() is False


class _Dead(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)

    def is_alive(self):
        return False


def _running_job(engine, proposal, run_status=None):
    """A running job (its thread already dead) and, when `run_status` is set, its recorded writer run."""
    from app.models.write_job import WriteJob

    with Session(engine, expire_on_commit=False) as session:
        run = None
        if run_status is not None:
            run = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status=run_status,
                           error_message="Proposal writer failed: boom" if run_status == "failed" else None)
            session.add(run)
            session.commit()
        job = WriteJob(proposal_id=proposal.id, kind="write_proposal", payload_json="{}", status="running",
                       started_at=datetime.now(timezone.utc), agent_run_id=run.id if run else None)
        session.add(job)
        session.commit()
        return job.id, (run.id if run else None)


def _ledger_tokens(engine, run_id, *tokens):
    with Session(engine) as session:
        for total in tokens:
            session.add(LlmCall(
                caller="planning.documents",
                profile="proposal-writer",
                requested_model="scripted-model",
                outcome="ok",
                total_tokens=total,
                usage_source="gateway",
                agent_run_id=run_id,
            ))
        session.commit()


def test_reaped_job_whose_run_completed_is_completed(engine, proposal):
    """_finish failed after a completed run: the write is done, so the caller is never told to submit it again."""
    from app.services import write_jobs

    job_id, run_id = _running_job(engine, proposal, "completed")
    assert write_jobs.reap_dead(engine, {job_id: _Dead()}) == 1
    job = _job(engine, job_id)
    assert (job.status, job.error, job.agent_run_id) == ("completed", None, run_id) and job.finished_at is not None
    with Session(engine) as session:
        assert session.get(AgentRun, run_id).status == "completed"


def test_reaped_job_whose_run_still_runs_stopped_unexpectedly(engine, proposal):
    from app.services import write_jobs

    job_id, run_id = _running_job(engine, proposal, "running")
    assert write_jobs.reap_dead(engine, {job_id: _Dead()}) == 1
    job = _job(engine, job_id)
    assert (job.status, job.error) == ("failed", STOPPED)
    with Session(engine) as session:
        run = session.get(AgentRun, run_id)
        assert (run.status, run.error_message) == ("failed", STOPPED) and run.completed_at is not None


def test_reaped_running_run_preserves_measured_ledger_tokens(engine, proposal):
    from app.services import write_jobs

    job_id, run_id = _running_job(engine, proposal, "running")
    _ledger_tokens(engine, run_id, 5, 7)
    assert write_jobs.reap_dead(engine, {job_id: _Dead()}) == 1
    with Session(engine) as session:
        run = session.get(AgentRun, run_id)
        assert run.status == "failed" and run.tokens_used == 12


def test_reaped_job_without_a_run_stopped_unexpectedly(engine, proposal):
    from app.services import write_jobs

    job_id, _ = _running_job(engine, proposal)
    assert write_jobs.reap_dead(engine, {job_id: _Dead()}) == 1
    assert (_job(engine, job_id).status, _job(engine, job_id).error) == ("failed", STOPPED)


def test_reaped_job_whose_run_failed_keeps_the_run_error(engine, proposal):
    from app.services import write_jobs

    job_id, _ = _running_job(engine, proposal, "failed")
    assert write_jobs.reap_dead(engine, {job_id: _Dead()}) == 1
    job = _job(engine, job_id)
    assert (job.status, job.error) == ("failed", "Proposal writer failed: boom")


# --- residual fixes: a held write says so, the hold logs its start and end ------------------------------------------

HELD = "model rotation pending"


def test_write_job_shows_held_while_rotation_pending(api, engine, proposal, fake_writer, hermes_dir):
    """N2: a queued write held by a pending model rotation reads held, so the caller knows why it is not starting."""
    from uuid import UUID

    from app.services import llm_roles, write_jobs

    rotation = llm_roles.open_hermes_module("rotation")
    request_id = rotation.submit(hermes_dir / "state", {"preset": "standard"})
    posted = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true")
    assert posted.status_code == 202 and posted.json()["held"] == HELD
    url = f"/api/v1/proposals/{proposal.id}/agents/write-jobs/{posted.json()['id']}"
    body = api.get(url).json()
    assert (body["status"], body["held"]) == ("queued", HELD)

    (hermes_dir / "state" / "requests" / f"{request_id}.json").unlink()  # the host took it
    assert api.get(url).json()["held"] is None
    assert write_jobs.claim_next(engine, 1) == UUID(body["id"])
    rotation.submit(hermes_dir / "state", {"preset": "standard"})  # a running write is not held
    assert api.get(url).json()["held"] is None


def test_hold_logs_once_on_start_and_end(engine, monkeypatch, caplog):
    """N2: the write worker logs one WARNING when it starts holding for a pending rotation and one INFO when the hold
    ends, never once per poll."""
    import logging

    from app.services import model_rotation, write_jobs

    state = {"pending": True, "checks": 0}

    def pending():
        state["checks"] += 1
        return state["pending"]

    monkeypatch.setattr(model_rotation, "rotation_pending", pending)
    caplog.set_level(logging.INFO, logger="app.services.write_jobs")
    stop = threading.Event()
    loop = threading.Thread(target=write_jobs.run_write_worker, args=(engine, stop), kwargs={"poll_seconds": 0},
                            daemon=True)
    loop.start()
    try:
        _wait(lambda: state["checks"] >= 10)
        state["pending"] = False
        target = state["checks"] + 10
        _wait(lambda: state["checks"] >= target)
    finally:
        stop.set()
        loop.join(timeout=10)
    held = [r for r in caplog.records if "holding new work: a model rotation is pending" in r.getMessage()]
    ended = [r for r in caplog.records if "hold ended" in r.getMessage()]
    assert [r.levelno for r in held] == [logging.WARNING]
    assert [r.levelno for r in ended] == [logging.INFO]


def test_startup_recovery_completes_job_whose_run_completed(engine, proposal):
    """Startup recovery settles by the recorded run's status, as the reaper does: a completed run completes the job
    (only settling the job was cut), a failed run fails it with the run's redacted error, and a run still running or
    none recorded fails the job (and the running run) with INTERRUPTED."""
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    done_id, done_run = _running_job(engine, proposal, "completed")
    failed_id, _ = _running_job(engine, _proposal(engine, "Failed"), "failed")
    cut_id, cut_run = _running_job(engine, _proposal(engine, "Cut"), "running")
    early_id, _ = _running_job(engine, _proposal(engine, "Early"))

    assert write_jobs.recover_interrupted(engine) == 4
    with Session(engine) as session:
        done, failed, cut, early = (session.get(WriteJob, i) for i in (done_id, failed_id, cut_id, early_id))
        assert (done.status, done.error, done.agent_run_id) == ("completed", None, done_run)
        assert done.finished_at is not None
        assert session.get(AgentRun, done_run).status == "completed"
        assert (failed.status, failed.error) == ("failed", "Proposal writer failed: boom")
        assert (cut.status, cut.error) == ("failed", INTERRUPTED)
        assert (session.get(AgentRun, cut_run).status, session.get(AgentRun, cut_run).error_message) == (
            "failed", INTERRUPTED)
        assert (early.status, early.error) == ("failed", INTERRUPTED)


def test_startup_interrupted_run_preserves_measured_ledger_tokens(engine, proposal):
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    job_id, run_id = _running_job(engine, proposal, "running")
    _ledger_tokens(engine, run_id, 3, 4, 5)
    assert write_jobs.recover_interrupted(engine) == 1
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        run = session.get(AgentRun, run_id)
        assert job.status == "failed" and job.error == INTERRUPTED
        assert run.status == "failed" and run.tokens_used == 12


def test_planning_documents_is_a_durable_write_kind():
    from app.models.write_job import WRITE_KINDS

    assert "planning_documents" in WRITE_KINDS


def test_startup_fails_orphaned_planning_documents_run(engine, proposal):
    from app.services import write_jobs

    with Session(engine) as session:
        run = AgentRun(
            proposal_id=proposal.id,
            agent_name="planning_documents",
            status="running",
            completed_at=None,
        )
        session.add(run)
        session.commit()
        run_id = run.id
        assert write_jobs.writer_running(session, proposal.id)

    _ledger_tokens(engine, run_id, 8, 6)
    assert write_jobs.recover_at_startup(engine) == 0
    with Session(engine) as session:
        run = session.get(AgentRun, run_id)
        assert run.status == "failed" and run.error_message == INTERRUPTED
        assert run.completed_at is not None and run.tokens_used == 14
        assert not write_jobs.writer_running(session, proposal.id)


# ---- a caller that lost the job id can find the job again (Updraft offerings alignment, P-6) ----

def test_a_proposals_write_jobs_can_be_listed_and_filtered_to_the_active_one(api, engine, proposal, fake_writer):
    from uuid import UUID

    from app.services import write_jobs

    url = f"/api/v1/proposals/{proposal.id}/agents/write-jobs"
    assert api.get(url).json() == [] and api.get(url, params={"active": "true"}).json() == []

    first = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true").json()
    [queued] = api.get(url, params={"active": "true"}).json()
    assert set(queued) == JOB_FIELDS and (queued["id"], queued["status"]) == (first["id"], "queued")

    assert write_jobs.claim_next(engine, 1) == UUID(first["id"])
    assert [job["status"] for job in api.get(url, params={"active": "true"}).json()] == ["running"]
    write_jobs.execute(engine, UUID(first["id"]))
    assert api.get(url, params={"active": "true"}).json() == []  # a finished job is not active

    second = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true").json()
    assert [job["id"] for job in api.get(url).json()] == [second["id"], first["id"]]  # newest first
    assert [job["id"] for job in api.get(url, params={"active": "true"}).json()] == [second["id"]]


def test_the_write_job_list_is_per_proposal_and_404_for_an_unknown_proposal(api, engine, proposal, fake_writer):
    other = _proposal(engine, "Other")
    api.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true")
    assert api.get(f"/api/v1/proposals/{other.id}/agents/write-jobs").json() == []
    assert api.get(f"/api/v1/proposals/{uuid4()}/agents/write-jobs").status_code == 404


# ---- the plan's queue terms, stamped on the job at enqueue (phase 3, plan 08: D-20, BILL-10, BILL-11) ----------------

WORKSPACE = uuid4()


def _on_plan(monkeypatch, key: str | None, **limits):
    """Every workspace is on this plan (None: nothing sets a plan, as with sign-in off). generation_usage._plan is the
    one reader the usage check and the queue terms share."""
    from northstar_auth.testing import make_plan

    from app.services import generation_usage

    plan = None if key is None else make_plan(key, **limits)
    monkeypatch.setattr(generation_usage, "_plan", lambda organization_id: plan)


def _workspace_proposal(engine, organization=WORKSPACE, title="Workspace proposal"):
    with Session(engine, expire_on_commit=False) as session:
        client = Client(company_name=title, organization_id=organization)
        session.add(client)
        session.commit()
        item = Proposal(client_id=client.id, title=title, organization_id=organization)
        session.add(item)
        session.commit()
        return item


def _stamped(engine, proposal, payload=None, **kwargs):
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal.id, "write_proposal", payload or {}, **kwargs).id
        session.commit()
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        return job.priority, job.org_concurrency


def test_a_job_that_names_neither_term_has_priority_0_and_no_concurrency_limit(engine, proposal):
    from app.models.write_job import WriteJob

    with Session(engine) as session:
        job = WriteJob(proposal_id=proposal.id, kind="write_proposal")
        session.add(job)
        session.commit()
        session.refresh(job)
        assert (job.priority, job.org_concurrency) == (0, None)


def test_a_founder_job_is_stamped_with_priority_1_and_one_running_generation(engine, monkeypatch):
    _on_plan(monkeypatch, "founder", proposal_generations_per_day=5, concurrent_generations=1, queue_priority=1)
    assert _stamped(engine, _workspace_proposal(engine)) == (1, 1)


def test_a_sales_rep_job_is_stamped_with_priority_0_and_one_running_generation(engine, monkeypatch):
    _on_plan(monkeypatch, "starter", proposal_generations_per_month=5, concurrent_generations=1)
    assert _stamped(engine, _workspace_proposal(engine)) == (0, 1)


def test_a_plan_without_the_keys_stamps_priority_0_and_no_limit(engine, monkeypatch):
    _on_plan(monkeypatch, "founders", proposal_generations_per_month=50)  # a legacy plan: no queue keys
    assert _stamped(engine, _workspace_proposal(engine)) == (0, None)


def test_a_workspace_with_no_plan_stamps_priority_0_and_no_limit(engine, monkeypatch):
    _on_plan(monkeypatch, None)
    assert _stamped(engine, _workspace_proposal(engine)) == (0, None)
    assert _stamped(engine, _workspace_proposal(engine, organization=None, title="No workspace")) == (0, None)


def test_the_terms_in_the_job_parameters_are_ignored(engine, monkeypatch):
    _on_plan(monkeypatch, "starter", proposal_generations_per_month=5, concurrent_generations=1)
    assert _stamped(engine, _workspace_proposal(engine), {"priority": 9, "org_concurrency": 7, "queue_priority": 9}) \
        == (0, 1)


def test_the_terms_in_the_request_body_are_ignored(api, engine, monkeypatch, fake_writer):
    from app.models.write_job import WriteJob

    _on_plan(monkeypatch, "starter", proposal_generations_per_month=5, concurrent_generations=1)
    proposal = _workspace_proposal(engine)

    answered = api.post(f"/api/v1/proposals/{proposal.id}/agents/write-from-input?background=true",
                        json={"input_text": "Notes.", "priority": 9, "org_concurrency": 7, "queue_priority": 9,
                              "concurrent_generations": 9})

    assert answered.status_code == 202, answered.text
    assert not {"priority", "org_concurrency"} & set(answered.json())  # the job read model does not carry them
    with Session(engine) as session:
        [job] = session.exec(select(WriteJob)).all()
    assert (job.priority, job.org_concurrency) == (0, 1)


def test_a_change_of_plan_applies_to_the_next_job_and_not_to_the_one_already_queued(engine, monkeypatch):
    _on_plan(monkeypatch, "starter", proposal_generations_per_month=5, concurrent_generations=1)
    first = _workspace_proposal(engine, title="First")
    assert _stamped(engine, first) == (0, 1)
    _on_plan(monkeypatch, "founder", proposal_generations_per_day=5, concurrent_generations=1, queue_priority=1)
    assert _stamped(engine, _workspace_proposal(engine, title="Second")) == (1, 1)


def test_migration_0037_adds_the_two_columns_with_their_defaults_and_removes_them_again():
    import importlib.util
    from pathlib import Path

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.pool import StaticPool

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0037_write_job_priority.py"
    spec = importlib.util.spec_from_file_location("rev0037", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ("0037", "0036")

    engine = create_engine("sqlite://", poolclass=StaticPool)
    with engine.begin() as connection:  # a write_job table as it was at 0036, with a job already in it
        connection.execute(text("CREATE TABLE write_job (id VARCHAR PRIMARY KEY, status VARCHAR NOT NULL)"))
        connection.execute(text("INSERT INTO write_job VALUES ('old', 'queued')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        columns = {c["name"]: c for c in inspect(connection).get_columns("write_job")}
        assert {"priority", "org_concurrency"} <= set(columns)
        assert columns["priority"]["nullable"] is False and columns["org_concurrency"]["nullable"] is True
        assert connection.execute(text("SELECT priority, org_concurrency FROM write_job")).one() == (0, None)
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert not {"priority", "org_concurrency"} & {c["name"] for c in inspect(connection).get_columns("write_job")}
        assert connection.execute(text("SELECT id FROM write_job")).scalar_one() == "old"


# --- FB-32 (12-05): the preview is warmed after a completed write -----------------------------------------------------

def test_a_completed_job_warms_the_preview_once_after_it_settles(engine, proposal, fake_writer, monkeypatch):
    from app.services import preview_cache, write_jobs

    seen = []

    def warm(organization_id, proposal_id):
        seen.append((organization_id, proposal_id, _job(engine, job.id).status))  # settled (committed) by now
        return True

    monkeypatch.setattr(preview_cache, "warm", warm)
    with Session(engine) as session:
        job = write_jobs.enqueue(session, proposal.id, "write_proposal", {})
    write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    assert seen == [(proposal.organization_id, proposal.id, "completed")]


def test_a_failed_job_warms_nothing(engine, proposal, monkeypatch):
    from app.services import preview_cache, write_jobs

    seen = []
    monkeypatch.setattr(preview_cache, "warm", lambda *args: seen.append(args) or True)

    def broken(session, proposal_id, kind, payload, **kwargs):
        raise RuntimeError("writer down")

    monkeypatch.setattr(write_jobs, "run_write", broken)
    with Session(engine) as session:
        write_jobs.enqueue(session, proposal.id, "write_proposal", {})
    write_jobs.execute(engine, write_jobs.claim_next(engine, 1))
    assert seen == []
