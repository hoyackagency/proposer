"""Inbox worker: leased claims, pinned imports, backoff, and read-only reconciliation (Task 5)."""

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select

import app.core.db as db
import app.main as main
from app.core.config import get_settings
from app.models import Client, Proposal, ProposalSource
from app.models.conch import ConchEventInbox, ConchSubmission
from app.services import conch_import_service, conch_submissions
from app.services import conch_inbox_worker as worker
from app.services.conch_client import ConchClient
from tests.conch_fakes import FakeConch, make_bundle

NOW = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'worker.db'}")
    SQLModel.metadata.create_all(engine)
    settings = get_settings()
    monkeypatch.setattr(settings, "conch_service_id", "conch")
    monkeypatch.setattr(settings, "conch_max_transcript_chars", 2_000_000)
    fake = FakeConch()
    client = ConchClient(settings, transport=fake.transport)
    yield engine, fake, client
    engine.dispose()


def make_submission(engine, fake: FakeConch, *, attempt: int = 1, status: str = "transcribing",
                    execution_state: str | None = "running", with_proposal: bool = True, job: dict | None = None,
                    proposal_uuid: UUID | None = None, **over) -> ConchSubmission:
    with Session(engine) as session:
        proposal_id = proposal_ref = proposal_uuid or uuid4()
        if with_proposal:
            client = Client(company_name="Co")
            session.add(client)
            session.commit()
            session.add(Proposal(id=proposal_id, client_id=client.id, title="Bid"))
            session.commit()
        job = job or fake.add_job(status=status, execution_state=execution_state, attempt=attempt,
                                  external_id=str(proposal_ref))
        fields = dict(proposal_id=proposal_id if with_proposal else None, proposal_ref=proposal_ref, service_id="conch",
                      submission_key=str(uuid4()), filename="a.wav", content_type="audio/wav", size_bytes=1,
                      sha256="a" * 64, outcome="submitted", job_id=job["id"], attempt=attempt,
                      remote_status="pending", execution_state="queued")
        fields.update(over)
        sub = ConchSubmission(**fields)
        session.add(sub)
        session.commit()
        session.refresh(sub)
        return sub


def add_event(engine, sub: ConchSubmission | None, *, event: str = "transcript.ready", revision: str | None = None,
              attempt: int = 1, job_id: str | None = None, external_id: UUID | None = None, state: str = "pending",
              **over) -> UUID:
    job_id = job_id or sub.job_id
    payload = {"schema_version": 1, "event_id": str(uuid4()), "event": event, "job_id": job_id, "attempt": attempt,
               "external_id": str(external_id or sub.proposal_ref), "status": "transcribing",
               "occurred_at": "2026-10-31T14:00:00+00:00"}
    if revision is not None:
        payload["transcript_revision"] = revision
        payload["transcript_url"] = f"/api/v1/jobs/{job_id}/transcript-bundle?revision={revision}"
    raw = json.dumps(payload)
    with Session(engine) as session:
        row = ConchEventInbox(service_id="conch", event_id=payload["event_id"], event_type=event, job_id=job_id,
                              attempt=attempt, payload=raw, payload_sha256="0" * 64,
                              submission_id=sub.id if sub is not None and state != "unbound" else None, state=state,
                              **over)
        session.add(row)
        session.commit()
        return row.id


def event_row(engine, event_id: UUID) -> ConchEventInbox:
    with Session(engine) as session:
        return session.get(ConchEventInbox, event_id)


def sources(engine) -> list[ProposalSource]:
    with Session(engine) as session:
        return list(session.exec(select(ProposalSource).order_by(ProposalSource.position)).all())


def submission(engine, sub_id: UUID) -> ConchSubmission:
    with Session(engine) as session:
        return session.get(ConchSubmission, sub_id)


def run_once(engine, client, now=NOW) -> UUID | None:
    event_id = worker.claim_next(engine, "test-worker", now)
    if event_id is not None:
        worker.process_event(engine, event_id, client, now)
    return event_id


def bundle_requests(fake: FakeConch) -> list:
    return [r for r in fake.requests if r.url.path.endswith("/transcript-bundle")]


# --- the happy path -----------------------------------------------------------------------------------------------

def test_ready_event_imports_one_unselected_source_and_marks_processed(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    bundle = fake.publish(make_bundle(sub.job_id, utterances=401, last_text="Export to SAP by March 3."))
    event_id = add_event(engine, sub, revision=bundle["revision"])

    assert run_once(engine, client) == event_id
    row = event_row(engine, event_id)
    assert row.state == "processed" and row.processed_at is not None and row.error is None
    assert row.lease_owner is None and row.lease_expires_at is None
    [source] = sources(engine)
    assert source.selected is False and source.reviewed_at is None
    assert source.revision == bundle["revision"] and source.job_id == sub.job_id and source.service_id == "conch"
    assert source.text.endswith("Export to SAP by March 3.") and len(source.text.splitlines()) == 401
    assert [r.url.params.get("revision") for r in bundle_requests(fake)] == [bundle["revision"]]
    refreshed = submission(engine, sub.id)
    assert refreshed.remote_status == "transcribing" and refreshed.execution_state == "running"
    assert run_once(engine, client) is None  # nothing left to claim


def test_worker_import_makes_the_proposal_source_backed(env) -> None:
    """Ruling R13: a proposal whose only source is an uploaded recording's transcript switches to source mode."""
    engine, fake, client = env
    sub = make_submission(engine, fake)
    with Session(engine) as session:
        assert session.get(Proposal, sub.proposal_id).source_backed is False
    bundle = fake.publish(make_bundle(sub.job_id))
    add_event(engine, sub, revision=bundle["revision"])

    assert run_once(engine, client) is not None
    with Session(engine) as session:
        assert session.get(Proposal, sub.proposal_id).source_backed is True


# --- leases ---------------------------------------------------------------------------------------------------------

def test_two_workers_never_import_the_same_event(env, monkeypatch) -> None:
    engine, fake, client = env
    for _ in range(5):  # two threads race for one event: exactly one wins the lease
        sub = make_submission(engine, fake)
        event_id = add_event(engine, sub, revision="c" * 64)
        barrier, results = threading.Barrier(2), []

        def claim(owner: str) -> None:
            barrier.wait()
            results.append(worker.claim_next(engine, owner, NOW))

        threads = [threading.Thread(target=claim, args=(f"w{i}",)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert sorted(results, key=str) == sorted([event_id, None], key=str)
        with Session(engine) as session:  # retire it so the next round races for a fresh event
            row = session.get(ConchEventInbox, event_id)
            row.state = "processed"
            session.add(row)
            session.commit()

    revisions = []
    for _ in range(20):
        sub = make_submission(engine, fake)
        bundle = fake.publish(make_bundle(sub.job_id), current=False)  # only the pinned path can import it
        revisions.append(bundle["revision"])
        add_event(engine, sub, revision=bundle["revision"])
    monkeypatch.setattr(worker, "TICK_SECONDS", 0.05)
    stop = threading.Event()
    threads = [threading.Thread(target=worker.run_worker, args=(engine, stop),
                                kwargs={"client_factory": lambda: client}, name=f"conch-test-{i}") for i in range(2)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with Session(engine) as session:
            left = session.exec(select(ConchEventInbox).where(ConchEventInbox.state == "pending")).all()
        if not left:
            break
        time.sleep(0.05)
    stop.set()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads)
    imported = sources(engine)
    assert len(imported) == 20
    assert sorted(s.revision for s in imported) == sorted(revisions)
    pinned = [r for r in bundle_requests(fake) if r.url.params.get("revision")]
    assert len(pinned) == 20  # every event was fetched once: no event was processed by both workers


def test_expired_lease_is_reclaimed_after_restart(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    bundle = fake.publish(make_bundle(sub.job_id))
    live = add_event(engine, sub, revision=bundle["revision"], lease_owner="other-live-worker",
                     lease_expires_at=NOW + timedelta(seconds=60))
    assert worker.claim_next(engine, "new-worker", NOW) is None  # a live lease is respected
    with Session(engine) as session:
        row = session.get(ConchEventInbox, live)
        row.lease_owner, row.lease_expires_at = "dead-worker", NOW - timedelta(seconds=1)
        session.add(row)
        session.commit()
    assert worker.claim_next(engine, "new-worker", NOW) == live
    row = event_row(engine, live)
    assert row.lease_owner == "new-worker"
    worker.process_event(engine, live, client, NOW)
    assert event_row(engine, live).state == "processed" and len(sources(engine)) == 1


# --- crash windows --------------------------------------------------------------------------------------------------

def test_crash_after_fetch_before_commit_recovers_without_duplicates(env, monkeypatch) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    bundle = fake.publish(make_bundle(sub.job_id))
    event_id = add_event(engine, sub, revision=bundle["revision"])
    real, calls = conch_import_service.import_bundle, []

    def crash_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("process died mid-import")
        return real(*args, **kwargs)

    monkeypatch.setattr(worker, "import_bundle", crash_once)
    run_once(engine, client)
    row = event_row(engine, event_id)
    assert row.state == "pending" and row.attempts == 1 and row.error
    assert row.lease_owner is None and row.next_attempt_at is not None
    assert sources(engine) == []
    assert run_once(engine, client) is None  # not due yet
    run_once(engine, client, NOW + timedelta(hours=1))
    assert event_row(engine, event_id).state == "processed"
    assert len(sources(engine)) == 1


def test_crash_after_source_commit_reimport_is_idempotent(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    bundle = fake.publish(make_bundle(sub.job_id))
    event_id = add_event(engine, sub, revision=bundle["revision"])
    with Session(engine) as session:  # the source committed, then the process died before the inbox update
        conch_import_service.import_bundle(session, proposal_id=sub.proposal_id, service_id="conch", bundle=bundle)
        session.commit()
    run_once(engine, client)
    assert event_row(engine, event_id).state == "processed"
    assert len(sources(engine)) == 1


# --- failures -------------------------------------------------------------------------------------------------------

def test_transient_errors_stay_pending_with_capped_backoff_then_import(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    bundle = fake.publish(make_bundle(sub.job_id))
    event_id = add_event(engine, sub, revision=bundle["revision"])
    fake.fail_always = 503
    now, delays = NOW, []
    for attempt in range(1, 15):  # well past the old cap of 10
        assert run_once(engine, client, now) == event_id
        row = event_row(engine, event_id)
        assert row.attempts == attempt and row.lease_owner is None
        assert row.state == "pending" and row.error == "Conch could not provide the transcript"
        due = row.next_attempt_at.replace(tzinfo=timezone.utc)
        delays.append((due - now).total_seconds())
        assert run_once(engine, client, due - timedelta(seconds=1)) is None  # backoff is honored
        now = due
    assert delays == [min(5 * 2 ** n, 3600) for n in range(1, 15)]
    assert max(delays) == 3600
    with Session(engine) as session:
        view = conch_submissions.recording_view(session, session.get(ConchSubmission, sub.id))
    assert view.import_state == "pending" and view.import_error == "Conch could not provide the transcript"

    fake.fail_always = None  # Conch is back: the next due attempt imports
    assert run_once(engine, client, now) == event_id
    row = event_row(engine, event_id)
    assert row.state == "processed" and row.error is None
    assert len(sources(engine)) == 1


def test_reconcile_route_rearms_an_event_exhausted_under_the_old_cap(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    bundle = fake.publish(make_bundle(sub.job_id))
    event_id = add_event(engine, sub, revision=bundle["revision"])
    permanent = add_event(engine, sub, revision="d" * 64)
    with Session(engine) as session:
        for eid, attempts in ((event_id, worker.MAX_ATTEMPTS), (permanent, 2)):
            row = session.get(ConchEventInbox, eid)
            row.state, row.attempts, row.error, row.next_attempt_at = "failed", attempts, "Conch could not be reached", None
            session.add(row)
        session.commit()
    with Session(engine) as session:
        assert worker.rearm_exhausted_readiness(session, sub.id, NOW) == 1
    assert event_row(engine, event_id).state == "pending"
    assert event_row(engine, permanent).state == "failed"  # a permanent failure is never re-armed
    assert run_once(engine, client, NOW) == event_id
    assert event_row(engine, event_id).state == "processed" and len(sources(engine)) == 1


def test_pinned_404_never_falls_back_to_current(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    fake.publish(make_bundle(sub.job_id, attempt=1, title="Current"))  # current exists, the pinned one does not
    event_id = add_event(engine, sub, revision="d" * 64)
    run_once(engine, client)
    row = event_row(engine, event_id)
    assert row.state == "failed" and row.error == "Pinned transcript revision no longer available in Conch"
    assert sources(engine) == []
    assert bundle_requests(fake) and all(r.url.params.get("revision") == "d" * 64 for r in bundle_requests(fake))


def test_unexpected_validation_error_fails_the_event_once(env, monkeypatch) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    bundle = fake.publish(make_bundle(sub.job_id))
    event_id = add_event(engine, sub, revision=bundle["revision"])

    def odd(*args, **kwargs):
        raise OverflowError("int too large to convert")

    monkeypatch.setattr(worker, "validate_bundle", odd)
    run_once(engine, client)
    row = event_row(engine, event_id)
    assert row.state == "failed" and row.error == "Transcript bundle could not be validated"
    assert "int too large" not in row.error and sources(engine) == []


def test_invalid_bundle_fails_with_its_message(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    bundle = fake.publish(make_bundle(sub.job_id, attempt=2))  # the event says attempt 1
    event_id = add_event(engine, sub, revision=bundle["revision"], attempt=1)
    run_once(engine, client)
    row = event_row(engine, event_id)
    assert row.state == "failed" and row.error == "Transcript belongs to a different attempt"


# --- ordering and attempts ------------------------------------------------------------------------------------------

def test_completed_before_ready_and_later_failure_keep_evidence(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake)
    bundle = fake.publish(make_bundle(sub.job_id))
    fake.jobs[sub.job_id].update(status="complete", execution_state="terminal")
    completed = add_event(engine, sub, event="job.completed")
    run_once(engine, client)
    assert event_row(engine, completed).state == "processed" and sources(engine) == []
    assert submission(engine, sub.id).remote_status == "complete"

    ready = add_event(engine, sub, revision=bundle["revision"])
    run_once(engine, client)
    assert event_row(engine, ready).state == "processed"
    [before] = sources(engine)

    fake.jobs[sub.job_id].update(status="failed", execution_state="terminal")
    failed = add_event(engine, sub, event="job.failed")
    run_once(engine, client)
    assert event_row(engine, failed).state == "processed"
    [after] = sources(engine)
    assert (after.id, after.text, after.revision, after.selected) == (before.id, before.text, before.revision, False)
    refreshed = submission(engine, sub.id)
    assert refreshed.remote_status == "failed" and refreshed.execution_state == "terminal"


def test_old_attempt_event_never_replaces_newer_source(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake, attempt=2)
    newer = fake.publish(make_bundle(sub.job_id, attempt=2, last_text="Attempt two."))
    older = fake.publish(make_bundle(sub.job_id, attempt=1, last_text="Attempt one."), current=False)
    with Session(engine) as session:
        row = conch_import_service.import_bundle(session, proposal_id=sub.proposal_id, service_id="conch", bundle=newer)
        row.selected, row.reviewed_at = True, NOW
        session.add(row)
        session.commit()
        newer_id = row.id
    event_id = add_event(engine, sub, revision=older["revision"], attempt=1)
    run_once(engine, client)
    assert event_row(engine, event_id).state == "processed"
    rows = {s.id: s for s in sources(engine)}
    assert len(rows) == 2
    kept = rows.pop(newer_id)
    assert kept.selected is True and kept.text.endswith("Attempt two.") and kept.revision == newer["revision"]
    [history] = rows.values()
    assert history.selected is False and history.attempt == 1 and history.text.endswith("Attempt one.")
    assert submission(engine, sub.id).attempt == 2  # never moved back


def test_future_attempt_event_refreshes_status_first(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake, attempt=1)
    fake.jobs[sub.job_id].update(attempt=2, status="transcribing", execution_state="running")
    bundle = fake.publish(make_bundle(sub.job_id, attempt=2))
    event_id = add_event(engine, sub, revision=bundle["revision"], attempt=2)
    run_once(engine, client)
    paths = [r.url.path for r in fake.requests]
    assert paths[0] == f"/api/v1/jobs/{sub.job_id}" and paths[1].endswith("/transcript-bundle")
    assert event_row(engine, event_id).state == "processed"
    assert submission(engine, sub.id).attempt == 2


def test_future_attempt_status_failure_does_not_block_the_pinned_import(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake, attempt=1)
    fake.jobs[sub.job_id].update(attempt=2)
    bundle = fake.publish(make_bundle(sub.job_id, attempt=2))
    event_id = add_event(engine, sub, revision=bundle["revision"], attempt=2)
    fake.fail_job_get = 404
    run_once(engine, client)
    row = event_row(engine, event_id)
    assert row.state == "processed" and row.error is None
    [source] = sources(engine)
    assert source.revision == bundle["revision"] and source.attempt == 2


def test_event_for_deleted_proposal_is_ignored_without_fetching(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake, with_proposal=False)
    event_id = add_event(engine, sub, revision="e" * 64)
    run_once(engine, client)
    assert event_row(engine, event_id).state == "ignored"
    assert bundle_requests(fake) == []


# --- reconciliation -------------------------------------------------------------------------------------------------

def test_unknown_job_is_stored_unbound_then_bound_by_reconcile_worker(env) -> None:
    engine, fake, client = env
    job = fake.add_job(status="transcribing", execution_state="running")
    proposal_ref = uuid4()
    bundle = fake.publish(make_bundle(job["id"]), current=False)
    unbound = add_event(engine, None, job_id=job["id"], external_id=proposal_ref, revision=bundle["revision"],
                        state="unbound")
    stranger = fake.add_job(status="transcribing", execution_state="running")
    mismatched = add_event(engine, None, job_id=stranger["id"], external_id=uuid4(), revision="f" * 64,
                           state="unbound")

    worker.reconcile(engine, client, NOW)  # no submission yet: nothing attaches by external_id alone
    assert event_row(engine, unbound).state == "unbound" and event_row(engine, unbound).submission_id is None
    assert run_once(engine, client) is None

    sub = make_submission(engine, fake, job=job, proposal_uuid=proposal_ref)  # the upload response committed late
    make_submission(engine, fake, job=stranger)  # this job belongs to a different proposal than the event claims

    worker.reconcile(engine, client, NOW)
    bound = event_row(engine, unbound)
    assert bound.state == "pending" and bound.submission_id == sub.id
    rejected = event_row(engine, mismatched)
    assert rejected.state == "failed" and rejected.error == "Event is bound to another proposal"
    assert run_once(engine, client) == unbound
    [source] = sources(engine)
    assert source.proposal_id == sub.proposal_id and source.revision == bundle["revision"]


def test_reconcile_recovers_readiness_without_callbacks(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake, status="complete", execution_state="terminal")
    bundle = fake.publish(make_bundle(sub.job_id))
    worker.reconcile(engine, client, NOW)
    [source] = sources(engine)
    assert source.revision == bundle["revision"] and source.selected is False
    refreshed = submission(engine, sub.id)
    assert refreshed.remote_status == "complete" and refreshed.execution_state == "terminal"
    worker.reconcile(engine, client, NOW)  # idempotent
    assert len(sources(engine)) == 1
    current = [r for r in bundle_requests(fake) if r.url.params.get("revision") is None]
    assert len(current) == 1  # a submission with a source is not fetched again


def test_reconcile_recovers_a_newer_attempt_despite_an_older_source(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake, attempt=2, status="complete", execution_state="terminal")
    older = make_bundle(sub.job_id, attempt=1, last_text="Attempt one.")
    with Session(engine) as session:
        row = conch_import_service.import_bundle(session, proposal_id=sub.proposal_id, service_id="conch", bundle=older)
        row.selected, row.reviewed_at = True, NOW
        session.add(row)
        session.commit()
        older_id = row.id
    newer = fake.publish(make_bundle(sub.job_id, attempt=2, last_text="Attempt two."))
    worker.reconcile(engine, client, NOW)  # no inbox rows: every attempt-2 callback was exhausted
    rows = {s.id: s for s in sources(engine)}
    assert len(rows) == 2
    kept = rows.pop(older_id)
    assert kept.selected is True and kept.revision == older["revision"] and kept.text.endswith("Attempt one.")
    [recovered] = rows.values()
    assert recovered.revision == newer["revision"] and recovered.attempt == 2 and recovered.selected is False
    worker.reconcile(engine, client, NOW)
    assert len(sources(engine)) == 2


def test_reconcile_waits_while_no_transcript_is_published(env) -> None:
    engine, fake, client = env
    sub = make_submission(engine, fake, status="transcribing", execution_state="running")
    worker.reconcile(engine, client, NOW)  # 409 TRANSCRIPT_NOT_READY: nothing yet, no error recorded
    assert sources(engine) == [] and submission(engine, sub.id).error is None


def test_reconcile_recovers_unknown_outcome_and_deletes_spool(env, tmp_path) -> None:
    engine, fake, client = env
    spool = tmp_path / "spool.wav"
    spool.write_bytes(b"RIFF")
    sub = make_submission(engine, fake, outcome="unknown", job_id=None, spool_path=str(spool))
    job = fake.add_job(status="pending", execution_state="held", attempt=1)
    fake.submissions[sub.submission_key] = job
    missing = make_submission(engine, fake, outcome="unknown", job_id=None, submission_key="never-arrived",
                              updated_at=NOW)
    worker.reconcile(engine, client, NOW)
    recovered = submission(engine, sub.id)
    assert recovered.outcome == "submitted" and recovered.job_id == job["id"]
    assert recovered.execution_state == "held" and recovered.attempt == 1
    assert recovered.spool_path is None and not spool.exists()
    still = submission(engine, missing.id)
    assert still.outcome == "unknown" and still.job_id is None  # recent: an upload may still be landing


def test_reconcile_marks_a_quiet_spool_less_unknown_upload_lost(env, tmp_path) -> None:
    engine, fake, client = env
    kept = tmp_path / "kept.wav"
    kept.write_bytes(b"RIFF")
    missing = make_submission(engine, fake, outcome="unknown", job_id=None, submission_key="never-arrived",
                              updated_at=NOW, spool_path=str(tmp_path / "gone.wav"))
    spooled = make_submission(engine, fake, outcome="unknown", job_id=None, submission_key="also-missing",
                              updated_at=NOW, spool_path=str(kept))
    later = NOW + timedelta(minutes=10)
    worker.reconcile(engine, client, later)
    lost = submission(engine, missing.id)
    assert lost.outcome == "lost" and lost.error == conch_submissions.LOST and lost.spool_path is None
    assert submission(engine, spooled.id).outcome == "unknown"  # its file can still be resent by the route
    lookups = len([c for c in fake.calls if "/job-submissions/" in c[1]])
    worker.reconcile(engine, client, later + timedelta(minutes=10))
    looked_up = [c[1] for c in fake.calls if "/job-submissions/" in c[1]][lookups:]
    assert looked_up and all("never-arrived" not in path for path in looked_up)


def test_worker_and_reconcile_never_call_start_or_retry(env, monkeypatch) -> None:
    engine, fake, client = env
    fake.forbid_start_retry = True
    held = make_submission(engine, fake, status="pending", execution_state="held")
    failed = make_submission(engine, fake, status="failed", execution_state="terminal")
    add_event(engine, failed, event="job.failed")
    bundle = fake.publish(make_bundle(held.job_id))
    add_event(engine, held, revision=bundle["revision"])
    unknown = make_submission(engine, fake, outcome="unknown", job_id=None)
    fake.submissions[unknown.submission_key] = fake.add_job(status="failed", execution_state="terminal")
    monkeypatch.setattr(worker, "TICK_SECONDS", 0.02)
    stop = threading.Event()
    thread = threading.Thread(target=worker.run_worker, args=(engine, stop), kwargs={"client_factory": lambda: client})
    thread.start()
    time.sleep(0.5)
    stop.set()
    thread.join(timeout=10)
    worker.reconcile(engine, client, NOW)
    assert fake.forbidden == []
    assert not [path for _, path in fake.calls if path.endswith(("/start", "/retry"))]
    assert fake.calls  # it did talk to Conch, read-only


def test_lifespan_starts_worker_only_when_both_flags_set(monkeypatch) -> None:
    started = []

    def fake_worker(engine, stop, client_factory=None):
        started.append(threading.current_thread().name)
        stop.wait(10)

    monkeypatch.setattr(worker, "run_worker", fake_worker)
    # Three app starts in a row would run three status threads on the shared in-memory engine at once.
    monkeypatch.setattr(main, "_log_llm_status", lambda: None)
    for enabled, inbox, expected in ((True, True, True), (True, False, False), (False, True, False)):
        monkeypatch.setattr(main.settings, "conch_enabled", enabled)
        monkeypatch.setattr(main.settings, "conch_inbox_worker_enabled", inbox)
        with TestClient(main.app):
            names = [thread.name for thread in threading.enumerate()]
            assert ("conch-inbox-worker" in names) is expected
        for thread in threading.enumerate():
            if thread.name == "conch-inbox-worker":
                thread.join(timeout=5)
    assert started == ["conch-inbox-worker"]
