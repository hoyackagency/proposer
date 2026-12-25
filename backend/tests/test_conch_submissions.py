"""Recording submission lifecycle (Task 8, guide §2, §3, §8): held uploads, reconciliation, approval, cancel, retry."""

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select

import app.core.db as db
import app.services.proposal_writer_service as pws
from app.core.config import get_settings
from app.core.db import get_session
from app.main import app
from app.models import Client, Proposal
from app.models.conch import ConchSubmission
from app.services import conch_client, conch_submissions
from app.services import conch_inbox_worker as worker
from app.services.conch_client import ConchClient
from tests.conch_fakes import FakeConch, file_bytes, make_bundle
from tests.test_conch_callbacks import SECRET, sign
from tests.test_source_backed_generation import Capture, _writer_mocks

WAV = b"RIFF" + b"\x00" * 60 + b"synthetic-audio-bytes"


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'recordings.db'}")
    SQLModel.metadata.create_all(engine)

    def override():
        with Session(engine) as session:
            yield session

    settings = get_settings()
    monkeypatch.setattr(settings, "conch_enabled", True)
    monkeypatch.setattr(settings, "conch_service_id", "conch")
    monkeypatch.setattr(settings, "conch_callback_secret", SECRET)
    monkeypatch.setattr(settings, "conch_max_upload_size_mb", 1)
    monkeypatch.setattr(settings, "conch_spool_dir", str(tmp_path / "spool"))
    fake = FakeConch()
    monkeypatch.setattr(conch_client, "TRANSPORT", fake.transport)
    sleeps: list[float] = []
    monkeypatch.setattr(conch_submissions, "SLEEP", sleeps.append)
    app.dependency_overrides[get_session] = override
    yield TestClient(app), engine, fake, sleeps, tmp_path / "spool"
    app.dependency_overrides.pop(get_session, None)
    engine.dispose()


def make_proposal(engine) -> UUID:
    with Session(engine) as session:
        client = Client(company_name="Golden Co", billing_rate=150)
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Pilot")
        session.add(proposal)
        session.commit()
        return proposal.id


def base(proposal_id: UUID) -> str:
    return f"/api/v1/proposals/{proposal_id}/recordings"


def upload(http: TestClient, proposal_id: UUID, data: bytes = WAV, name: str = "call.wav", **form):
    return http.post(base(proposal_id), files={"file": (name, data, "audio/wav")},
                     data={k: str(v) for k, v in form.items()})


def rows(engine) -> list[ConchSubmission]:
    with Session(engine) as session:
        return list(session.exec(select(ConchSubmission)).all())


def job_calls(fake: FakeConch, suffix: str = "") -> list[tuple[str, str]]:
    return [c for c in fake.calls if "/jobs" in c[1] and c[1].endswith(suffix)]


def spooled(spool: Path) -> list[Path]:
    return [p for p in spool.iterdir()] if spool.exists() else []


# --- upload ---------------------------------------------------------------------------------------------------------

def test_upload_persists_key_before_relay_and_returns_held(env) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    seen: list[ConchSubmission] = []

    def check_row(request) -> None:
        found = rows(engine)
        assert len(found) == 1 and found[0].outcome == "uploading"
        assert found[0].submission_key == request.headers["idempotency-key"]
        assert Path(found[0].spool_path).exists()
        seen.extend(found)

    fake.on_upload = check_row
    response = upload(http, proposal_id, title="Kickoff call", language_hint="en", speaker_count_hint=3)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["execution_state"] == "held" and body["outcome"] == "submitted" and body["attempt"] == 1
    assert body["job_id"] in fake.jobs and body["title"] == "Kickoff call" and body["size_bytes"] == len(WAV)
    assert body["import_state"] == "none" and body["transcript_source_ids"] == [] and body["stale"] is False
    assert seen, "the submission row must exist when the upload reaches Conch"
    assert not job_calls(fake, "/start")
    assert fake.uploads == [(seen[0].submission_key, WAV)]
    sent = fake.last_upload.content
    for field in (b'name="profile"\r\n\r\ntranscription', b'name="defer_start"\r\n\r\ntrue',
                  f'name="external_id"\r\n\r\n{proposal_id}'.encode(), b'name="language_hint"\r\n\r\nen',
                  b'name="speaker_count_hint"\r\n\r\n3'):
        assert field in sent
    (row,) = rows(engine)
    assert row.outcome == "submitted" and row.spool_path is None and row.job_id == body["job_id"]
    assert row.submission_key == seen[0].submission_key
    assert spooled(spool) == []


def test_upload_rejects_bad_extension_empty_and_oversize_before_relay(env, monkeypatch) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    fake.capabilities["max_upload_bytes"] = 1000  # lower than Proposer's 1 MiB

    assert upload(http, proposal_id, name="call.pdf").status_code == 422
    assert upload(http, proposal_id, data=b"").status_code == 422
    assert upload(http, proposal_id, data=b"x" * 2000).status_code == 413  # streamed copy aborts at the limit
    assert upload(http, proposal_id, data=b"x" * 300_000).status_code == 413  # declared size refused before reading
    assert upload(http, proposal_id, language_hint="EN").status_code == 422
    assert upload(http, proposal_id, speaker_count_hint=31).status_code == 422
    assert upload(http, proposal_id, speaker_count_hint=0).status_code == 422

    fake.capabilities["max_upload_bytes"] = 10 * 1024**3  # now Proposer's own 1 MiB is the lower limit
    assert upload(http, proposal_id, data=b"x" * (2**20 + 1)).status_code == 413

    assert job_calls(fake) == []
    assert fake.uploads == []
    assert rows(engine) == []
    assert spooled(spool) == []


def test_upload_answers_404_for_a_missing_proposal(env) -> None:
    http, _, fake, _, _ = env
    assert upload(http, uuid4()).status_code == 404
    assert job_calls(fake) == []


def test_missing_proposal_is_refused_before_preflight_or_reading_the_body(env) -> None:
    http, _, fake, _, _ = env
    oversized = WAV + b"\x00" * (2 * 1024 * 1024)  # past the 1 MiB cap: reading it first would answer 413
    response = upload(http, uuid4(), data=oversized)
    assert response.status_code == 404 and response.json()["detail"] == "Proposal not found"
    assert fake.calls == []  # not even the capability preflight


def test_lost_upload_response_reconciles_the_same_job(env) -> None:
    http, engine, fake, sleeps, spool = env
    proposal_id = make_proposal(engine)
    fake.drop_upload_response = True

    response = upload(http, proposal_id)
    assert response.status_code == 202, response.text
    assert response.json()["outcome"] == "unknown" and response.json()["job_id"] is None
    (row,) = rows(engine)
    key = row.submission_key
    assert Path(row.spool_path).exists()

    fake.drop_upload_response = False
    reconciled = http.post(f"{base(proposal_id)}/{row.id}/reconcile")
    assert reconciled.status_code == 200, reconciled.text
    assert reconciled.json()["outcome"] == "submitted"
    assert list(fake.jobs) == [reconciled.json()["job_id"]]  # one remote job
    assert len(fake.uploads) == 1  # found by lookup: nothing retransmitted
    (row,) = rows(engine)
    assert row.submission_key == key and row.spool_path is None and row.execution_state == "held"
    assert spooled(spool) == [] and sleeps == []
    assert not job_calls(fake, "/start")


def test_404_during_inflight_upload_keeps_the_key(env) -> None:
    http, engine, fake, sleeps, spool = env
    proposal_id = make_proposal(engine)

    # Lookup misses twice while the upload is still landing, then finds it: no retransmission.
    fake.drop_upload_response = True
    first = upload(http, proposal_id).json()
    fake.drop_upload_response = False
    fake.lookup_misses = 2
    done = http.post(f"{base(proposal_id)}/{first['id']}/reconcile").json()
    assert done["outcome"] == "submitted" and sleeps == [1, 2]
    assert len(fake.uploads) == 1

    # Lookup never finds it: one retransmission of the identical spooled bytes under the same key.
    sleeps.clear()
    fake.drop_upload_response = True
    second = upload(http, proposal_id, data=WAV + b"-second").json()
    fake.drop_upload_response = False
    fake.lookup_misses = 3
    done = http.post(f"{base(proposal_id)}/{second['id']}/reconcile").json()
    assert done["outcome"] == "submitted" and sleeps == [1, 2, 4]
    second_uploads = fake.uploads[1:]
    assert len(second_uploads) == 2  # the original and at most one retransmission
    assert second_uploads[0] == second_uploads[1]  # same key, identical bytes
    assert len(fake.jobs) == 2  # the retransmission replayed the job Conch already had
    keys = {row.submission_key for row in rows(engine)}
    assert len(keys) == 2 and {k for k, _ in fake.uploads} == keys
    assert spooled(spool) == []


def test_changed_content_under_same_key_shows_conflict(env) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    fake.drop_upload_response = True
    created = upload(http, proposal_id).json()
    fake.drop_upload_response = False
    (row,) = rows(engine)
    key = row.submission_key
    Path(row.spool_path).write_bytes(WAV + b"-altered")  # the retained input no longer matches the key
    fake.lookup_misses = 4  # three backoff lookups and the final lookup after the conflict all miss

    response = http.post(f"{base(proposal_id)}/{created['id']}/reconcile")
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "A different upload already used this key"
    (row,) = rows(engine)
    assert row.submission_key == key and row.outcome == "rejected" and row.error == response.json()["detail"]
    assert row.spool_path is None and spooled(spool) == []
    assert {k for k, _ in fake.uploads} == {key}  # never a new key
    listed = http.get(base(proposal_id)).json()
    assert listed[0]["outcome"] == "rejected" and listed[0]["error"] == "A different upload already used this key"
    # A rejected row is final: reconcile does not look it up or retransmit again.
    calls = len(fake.calls)
    assert http.post(f"{base(proposal_id)}/{created['id']}/reconcile").json()["outcome"] == "rejected"
    assert len(fake.calls) == calls


def test_conflict_on_retransmission_adopts_the_job_a_final_lookup_finds(env) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    fake.drop_upload_response = True
    created = upload(http, proposal_id).json()
    fake.drop_upload_response = False
    (row,) = rows(engine)
    Path(row.spool_path).write_bytes(WAV + b"-altered")
    fake.lookup_misses = 3  # the final lookup after the conflict finds the job the key already has

    body = http.post(f"{base(proposal_id)}/{created['id']}/reconcile").json()
    assert body["outcome"] == "submitted" and body["job_id"] == list(fake.jobs)[0]
    assert len(fake.jobs) == 1 and spooled(spool) == []


def test_definitive_rejection_of_a_retransmission_is_final(env) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    fake.drop_upload_response = True
    created = upload(http, proposal_id).json()
    fake.drop_upload_response = False
    fake.lookup_misses = 3
    from tests.conch_fakes import _error

    fake._upload = lambda request: _error(422, "INVALID_CONFIG", "Unsupported recording")
    response = http.post(f"{base(proposal_id)}/{created['id']}/reconcile")
    assert response.status_code == 422
    (row,) = rows(engine)
    assert row.outcome == "rejected" and "Unsupported recording" in row.error and spooled(spool) == []


def test_reconcile_without_spool_marks_the_upload_lost(env) -> None:
    http, engine, fake, sleeps, _ = env
    proposal_id = make_proposal(engine)
    fake.drop_upload_response = True
    created = upload(http, proposal_id).json()
    (row,) = rows(engine)
    Path(row.spool_path).unlink()  # e.g. the container restarted without the spool volume
    fake.lookup_misses = 3
    response = http.post(f"{base(proposal_id)}/{created['id']}/reconcile")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"] == "lost" and body["error"] == conch_submissions.LOST
    assert sleeps == [1, 2, 4]  # only after the bounded backoff
    assert len(fake.uploads) == 1
    (row,) = rows(engine)
    assert row.spool_path is None and conch_submissions.needs_reconcile(row) is False
    lookups = len([c for c in fake.calls if "/job-submissions/" in c[1]])
    again = http.post(f"{base(proposal_id)}/{created['id']}/reconcile").json()  # terminal: never looked up again
    assert again["outcome"] == "lost"
    assert len([c for c in fake.calls if "/job-submissions/" in c[1]]) == lookups


def test_possibly_live_upload_without_spool_stays_unknown(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    fake.drop_upload_response = True
    created = upload(http, proposal_id).json()
    with Session(engine) as session:
        row = session.get(ConchSubmission, UUID(created["id"]))
        Path(row.spool_path).unlink()
        row.outcome, row.updated_at = "uploading", datetime(2020, 1, 1, tzinfo=timezone.utc)  # stale relay
        session.add(row)
        session.commit()
    fake.lookup_misses = 3
    body = http.post(f"{base(proposal_id)}/{created['id']}/reconcile").json()
    assert body["outcome"] == "unknown" and body["error"] == "Submission outcome unknown; reconciliation pending"


# --- start ----------------------------------------------------------------------------------------------------------

def test_start_requires_the_observed_attempt_and_explicit_true(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    start = f"{base(proposal_id)}/{created['id']}/start"

    assert http.post(start, json={"attempt": 1, "approved": False}).status_code == 422
    assert http.post(start, json={"attempt": 1}).status_code == 422
    assert http.post(start, json={"attempt": 1, "approved": "true"}).status_code == 422
    stale = http.post(start, json={"attempt": 2, "approved": True})
    assert stale.status_code == 409 and "attempt 1" in stale.json()["detail"]
    assert not job_calls(fake, "/start")

    started = http.post(start, json={"attempt": 1, "approved": True})
    assert started.status_code == 200, started.text
    assert started.json()["execution_state"] == "queued" and started.json()["approved_attempt"] == 1
    assert started.json()["approved_at"]
    starts = [r for r in fake.requests if r.url.path.endswith("/start")]
    assert len(starts) == 1 and json.loads(starts[0].content) == {"attempt": 1, "approved": True}

    replay = http.post(start, json={"attempt": 1, "approved": True})  # same attempt while queued: the refreshed row
    assert replay.status_code == 200 and replay.json()["execution_state"] == "queued"
    assert len(job_calls(fake, "/start")) == 1

    other = make_proposal(engine)
    assert http.post(f"{base(other)}/{created['id']}/start", json={"attempt": 1, "approved": True}).status_code == 404


def test_start_conflict_from_conch_refreshes_and_answers_409(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    job = fake.jobs[created["job_id"]]
    original = fake._start

    def cancelled_meanwhile(job_row, body):
        job_row["execution_state"], job_row["status"] = "terminal", "cancelled"
        return original(job_row, body)

    fake._start = cancelled_meanwhile
    response = http.post(f"{base(proposal_id)}/{created['id']}/start", json={"attempt": 1, "approved": True})
    assert response.status_code == 409
    (row,) = rows(engine)
    assert row.execution_state == "terminal" and row.remote_status == "cancelled" and job["attempt"] == 1


# --- refresh, callbacks, retry ----------------------------------------------------------------------------------------

def test_refresh_callback_and_retry_never_start(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    job_id = created["job_id"]

    listed = http.get(base(proposal_id))
    assert listed.status_code == 200 and listed.json()[0]["execution_state"] == "held"

    fake.jobs[job_id].update(status="complete", execution_state="terminal")
    bundle = fake.publish(make_bundle(job_id, attempt=1))
    event = {"schema_version": 1, "event_id": str(uuid4()), "event": "transcript.ready", "job_id": job_id,
             "attempt": 1, "external_id": str(proposal_id), "status": "complete",
             "occurred_at": "2026-10-31T14:00:00+00:00", "transcript_revision": bundle["revision"],
             "transcript_url": f"/api/v1/jobs/{job_id}/transcript-bundle?revision={bundle['revision']}"}
    raw = json.dumps(event).encode()
    ts = str(int(time.time()))
    received = http.post("/api/v1/integrations/conch/events", content=raw, headers={
        "X-Conch-Event-ID": event["event_id"], "X-Conch-Timestamp": ts, "X-Conch-Signature": sign(raw, ts)})
    assert received.status_code == 204, received.text

    pending = http.get(base(proposal_id)).json()[0]
    assert pending["import_state"] == "pending"
    now = datetime.now(timezone.utc)
    event_id = worker.claim_next(engine, "test", now)
    worker.process_event(engine, event_id, ConchClient(get_settings(), transport=fake.transport), now)

    imported = http.get(base(proposal_id)).json()[0]
    assert imported["import_state"] == "imported" and len(imported["transcript_source_ids"]) == 1
    assert imported["remote_status"] == "complete"

    fake.jobs[job_id].update(status="failed", execution_state="terminal")
    retried = http.post(f"{base(proposal_id)}/{created['id']}/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json()["attempt"] == 2 and retried.json()["execution_state"] == "held"
    assert not job_calls(fake, "/start")


def test_list_marks_stale_when_conch_is_unreachable(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    upload(http, proposal_id)
    fake.fail_always = 503
    listed = http.get(base(proposal_id))
    assert listed.status_code == 200
    assert listed.json()[0]["stale"] is True and listed.json()[0]["execution_state"] == "held"


def test_cancel_stays_requested_until_upstream_stops(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    fake.jobs[created["job_id"]].update(status="transcribing", execution_state="running")
    cancel = f"{base(proposal_id)}/{created['id']}/cancel"

    requested = http.post(cancel)
    assert requested.status_code == 200, requested.text
    body = requested.json()
    assert body["execution_state"] == "cancel_requested" and body["remote_status"] != "cancelled"
    assert body["cancel_requested_at"]

    still = http.get(base(proposal_id)).json()[0]
    assert still["execution_state"] == "cancel_requested"

    fake.jobs[created["job_id"]].update(status="cancelled", execution_state="terminal")
    stopped = http.get(base(proposal_id)).json()[0]
    assert stopped["execution_state"] == "terminal" and stopped["remote_status"] == "cancelled"

    again = http.post(cancel)
    assert again.status_code == 409
    assert not job_calls(fake, "/start") and not job_calls(fake, "/retry")


def test_retry_response_loss_does_not_create_another_attempt(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    job = fake.jobs[created["job_id"]]
    job.update(status="failed", execution_state="terminal")
    retry = f"{base(proposal_id)}/{created['id']}/retry"

    fake.drop_retry_response = True  # Conch creates attempt 2, the response is lost
    adopted = http.post(retry)
    assert adopted.status_code == 200, adopted.text
    assert adopted.json()["attempt"] == 2 and adopted.json()["execution_state"] == "held"
    (row,) = rows(engine)
    assert row.retry_from_attempt == 1 and row.attempt == 2
    assert len(job_calls(fake, "/retry")) == 1

    fake.drop_retry_response = False
    second = http.post(retry)  # remote attempt 2 is held: nothing to retry
    assert second.status_code == 409
    assert len(job_calls(fake, "/retry")) == 1 and job["attempt"] == 2
    assert not job_calls(fake, "/start")


def test_interrupted_recording_can_be_retried_and_is_not_polled(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    job = fake.jobs[created["job_id"]]
    # Real Conch's recover_interrupted: execution_state "interrupted", status "failed".
    job.update(status="failed", execution_state="interrupted")
    listed = http.get(base(proposal_id)).json()[0]
    assert listed["execution_state"] == "interrupted"
    (row,) = rows(engine)
    assert conch_submissions.is_active(row) is False
    gets_before = len(job_calls(fake, ""))
    http.get(base(proposal_id))  # settled: listing does not poll Conch for it again
    assert len(job_calls(fake, "")) == gets_before

    retried = http.post(f"{base(proposal_id)}/{created['id']}/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json()["attempt"] == 2 and retried.json()["execution_state"] == "held"
    assert len(job_calls(fake, "/retry")) == 1 and not job_calls(fake, "/start")


def test_reconcile_route_rearms_exhausted_readiness_events(env) -> None:
    from app.models.conch import ConchEventInbox

    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    with Session(engine) as session:
        event = ConchEventInbox(service_id="conch", event_id=str(uuid4()), event_type="transcript.ready", payload_sha256="0" * 64,
                                job_id=created["job_id"], attempt=1, submission_id=UUID(created["id"]),
                                payload="{}", state="failed", attempts=worker.MAX_ATTEMPTS, error="Conch could not be reached")
        session.add(event)
        session.commit()
        event_id = event.id
    failed = http.get(base(proposal_id)).json()[0]
    assert failed["import_state"] == "failed"
    response = http.post(f"{base(proposal_id)}/{created['id']}/reconcile")
    assert response.status_code == 200, response.text
    assert response.json()["import_state"] == "pending"
    with Session(engine) as session:
        row = session.get(ConchEventInbox, event_id)
        assert row.state == "pending" and row.next_attempt_at is not None
    assert not job_calls(fake, "/start") and not job_calls(fake, "/retry")


def test_retry_adopts_a_newer_remote_attempt_without_calling_retry(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    fake.jobs[created["job_id"]].update(attempt=3, status="failed", execution_state="terminal")
    adopted = http.post(f"{base(proposal_id)}/{created['id']}/retry")
    assert adopted.status_code == 200 and adopted.json()["attempt"] == 3
    assert job_calls(fake, "/retry") == []


def test_concurrent_retries_call_conch_once(env) -> None:
    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    fake.jobs[created["job_id"]].update(status="failed", execution_state="terminal")
    original = fake._retry

    def slow_retry(job):
        time.sleep(0.2)
        return original(job)

    fake._retry = slow_retry
    statuses: list[int] = []

    def go() -> None:
        statuses.append(http.post(f"{base(proposal_id)}/{created['id']}/retry").status_code)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(job_calls(fake, "/retry")) == 1
    assert sorted(statuses) == [200, 409]
    assert fake.jobs[created["job_id"]]["attempt"] == 2


# --- disabled or unreachable ----------------------------------------------------------------------------------------

def test_disabled_or_unreachable_conch_returns_503_and_other_routes_work(env, monkeypatch) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    created = upload(http, proposal_id).json()
    settings = get_settings()

    monkeypatch.setattr(settings, "conch_enabled", False)
    assert upload(http, proposal_id).status_code == 503
    for action in ("start", "cancel", "retry", "reconcile"):
        body = {"attempt": 1, "approved": True} if action == "start" else None
        assert http.post(f"{base(proposal_id)}/{created['id']}/{action}", json=body).status_code == 503, action
    assert http.get(base(proposal_id)).status_code == 503
    assert http.get(f"/api/v1/proposals/{proposal_id}/sources").status_code == 200

    monkeypatch.setattr(settings, "conch_enabled", True)
    fake.fail_always = 503
    assert upload(http, proposal_id).status_code == 503
    assert len(rows(engine)) == 1 and spooled(spool) == []
    fake.fail_always = None
    fake.capabilities["explicit_start"] = False  # incompatible Conch: preflight fails
    assert upload(http, proposal_id).status_code == 503
    assert len(rows(engine)) == 1

    assert http.get(f"/api/v1/proposals/{proposal_id}").status_code == 200
    _writer_mocks(monkeypatch)
    monkeypatch.setattr(pws, "_run_writer_tasks", Capture())
    legacy = http.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input", json={"input_text": "Notes."})
    assert legacy.status_code == 200, legacy.text
    assert not job_calls(fake, "/start")


# --- chunked bodies and abandoned uploads -----------------------------------------------------------------------------

def test_chunked_upload_over_the_limit_is_refused_while_reading(env, monkeypatch) -> None:
    from starlette import formparsers

    from app.api.routes import recordings

    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    fake.capabilities["max_upload_bytes"] = 1000
    boundary = "recordingboundary"
    sent: list[int] = []
    parsed: list[int] = []  # bytes the multipart parser saw for parts (it spools file parts to temp files)
    original = formparsers.MultiPartParser.on_part_data

    def counting(self, data, start, end):
        parsed.append(end - start)
        return original(self, data, start, end)

    monkeypatch.setattr(formparsers.MultiPartParser, "on_part_data", counting)

    def body():
        yield (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"call.wav\"\r\n"
               "Content-Type: audio/wav\r\n\r\n").encode()
        for _ in range(200):  # 200 x 4 KiB, far past limit + allowance; no Content-Length is sent
            sent.append(4096)
            yield b"x" * 4096
        yield f"\r\n--{boundary}--\r\n".encode()

    response = http.post(base(proposal_id), content=body(),
                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert response.status_code == 413, response.text
    assert sum(parsed) <= 1000 + recordings.MULTIPART_ALLOWANCE  # refused at the cap, not after spooling it all
    assert job_calls(fake) == [] and fake.uploads == []
    assert rows(engine) == [] and spooled(spool) == []


def _abandon_upload(engine, fake: FakeConch, proposal_id: UUID, *, age_seconds: int, committed_remotely: bool,
                    spool: Path) -> ConchSubmission:
    """An "uploading" row as a crash mid-relay leaves it, optionally with Conch having committed the job."""
    from datetime import timedelta

    spool.mkdir(parents=True, exist_ok=True)
    spool_file = spool / str(uuid4())
    spool_file.write_bytes(WAV)
    key = str(uuid4())
    if committed_remotely:
        fake.submissions[key] = fake.add_job(external_id=str(proposal_id))
    touched = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    with Session(engine) as session:
        sub = ConchSubmission(proposal_id=proposal_id, proposal_ref=proposal_id, service_id="conch",
                              submission_key=key, filename="call.wav", content_type="audio/wav", size_bytes=len(WAV),
                              sha256="a" * 64, spool_path=str(spool_file), outcome="uploading", created_at=touched,
                              updated_at=touched)
        session.add(sub)
        session.commit()
        session.refresh(sub)
        return sub


def test_stale_uploading_row_is_adopted_by_the_worker_and_a_fresh_one_is_left_alone(env) -> None:
    _, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    stale = _abandon_upload(engine, fake, proposal_id, age_seconds=130, committed_remotely=True, spool=spool)
    fresh = _abandon_upload(engine, fake, proposal_id, age_seconds=60, committed_remotely=True, spool=spool)

    worker.reconcile(engine, ConchClient(get_settings(), transport=fake.transport), datetime.now(timezone.utc))

    with Session(engine) as session:
        adopted, untouched = session.get(ConchSubmission, stale.id), session.get(ConchSubmission, fresh.id)
    assert adopted.outcome == "submitted" and adopted.job_id == fake.submissions[stale.submission_key]["id"]
    assert adopted.submission_key == stale.submission_key and adopted.spool_path is None
    assert untouched.outcome == "uploading" and untouched.job_id is None and Path(untouched.spool_path).exists()
    lookups = [c for c in fake.calls if "/job-submissions/" in c[1]]
    assert lookups == [("GET", f"/api/v1/job-submissions/{stale.submission_key}")]
    assert not job_calls(fake, "/start") and fake.uploads == []


def test_stale_uploading_row_without_remote_job_is_reconciled_by_the_route(env) -> None:
    http, engine, fake, sleeps, spool = env
    proposal_id = make_proposal(engine)
    fresh = _abandon_upload(engine, fake, proposal_id, age_seconds=60, committed_remotely=False, spool=spool)
    stale = _abandon_upload(engine, fake, proposal_id, age_seconds=130, committed_remotely=False, spool=spool)

    left = http.post(f"{base(proposal_id)}/{fresh.id}/reconcile")
    assert left.status_code == 200 and left.json()["outcome"] == "uploading" and fake.calls == []

    done = http.post(f"{base(proposal_id)}/{stale.id}/reconcile")
    assert done.status_code == 200 and done.json()["outcome"] == "submitted"
    assert sleeps == [1, 2, 4] and fake.uploads == [(stale.submission_key, WAV)]  # same key, identical bytes


def test_heartbeat_bumps_updated_at_during_a_slow_read(env, monkeypatch) -> None:
    import io
    from datetime import timedelta

    _, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    sub = _abandon_upload(engine, fake, proposal_id, age_seconds=3600, committed_remotely=False, spool=spool)
    ticks = iter(range(0, 10_000, 10))  # every clock read is 10 s later: a slow read
    monkeypatch.setattr(conch_submissions, "CLOCK", lambda: next(ticks))
    beats: list[datetime] = []

    def updated_at() -> datetime:
        with Session(engine) as session:
            value = session.get(ConchSubmission, sub.id).updated_at
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    reader = conch_submissions.heartbeat_reader(engine, sub.id, io.BytesIO(b"x" * 10))
    before = updated_at()
    reader.read(1), reader.read(1)  # 10 s and 20 s after the start: throttled, no write
    assert updated_at() == before
    reader.read(1)  # 30 s: one heartbeat
    beats.append(updated_at())
    assert beats[0] > before + timedelta(minutes=59)
    assert not conch_submissions.needs_reconcile(session_row(engine, sub.id))
    reader.read(1), reader.read(1)  # 40 s, 50 s: throttled again
    assert updated_at() == beats[0]


def test_timer_heartbeat_keeps_a_post_eof_wait_fresh_and_stops_after(env, monkeypatch) -> None:
    from datetime import timedelta

    http, engine, fake, _, _ = env
    proposal_id = make_proposal(engine)
    monkeypatch.setattr(conch_submissions, "UPLOAD_HEARTBEAT_SECONDS", 0.05)
    seen: dict[str, datetime] = {}

    def updated_at() -> datetime:
        with Session(engine) as session:
            (row,) = session.exec(select(ConchSubmission)).all()
            value = row.updated_at
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    def slow_processing(request) -> None:  # the whole body has arrived; Conch now copies and hashes it
        seen["eof"] = updated_at()
        time.sleep(0.5)
        seen["late"] = updated_at()
        threads = [t for t in threading.enumerate() if t.name == "conch-upload-heartbeat"]
        seen["alive"] = bool(threads) and all(t.is_alive() for t in threads)

    fake.on_upload = slow_processing
    created = upload(http, proposal_id)
    assert created.status_code == 201, created.text
    assert seen["alive"] is True
    assert seen["late"] >= seen["eof"] + timedelta(seconds=0.2)  # beats kept landing during the post-EOF wait
    assert not [t for t in threading.enumerate() if t.name == "conch-upload-heartbeat"]  # stopped with submit_job
    settled = updated_at()
    time.sleep(0.2)
    assert updated_at() == settled


def test_upload_pulse_stops_promptly() -> None:
    pulse = conch_submissions.UploadPulse(None, uuid4(), interval=3600).start()
    assert pulse.alive
    pulse.stop()
    assert not pulse.alive


def session_row(engine, submission_id: UUID) -> ConchSubmission:
    with Session(engine) as session:
        return session.get(ConchSubmission, submission_id)


def test_recent_heartbeat_is_left_alone_and_a_quiet_one_is_reconciled(env) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    live = _abandon_upload(engine, fake, proposal_id, age_seconds=100, committed_remotely=False, spool=spool)
    quiet = _abandon_upload(engine, fake, proposal_id, age_seconds=121, committed_remotely=True, spool=spool)
    assert not conch_submissions.needs_reconcile(session_row(engine, live.id))
    assert conch_submissions.needs_reconcile(session_row(engine, quiet.id))
    assert http.post(f"{base(proposal_id)}/{live.id}/reconcile").json()["outcome"] == "uploading"
    assert http.post(f"{base(proposal_id)}/{quiet.id}/reconcile").json()["outcome"] == "submitted"
    assert fake.uploads == []


def test_rejected_retransmission_of_a_possibly_live_upload_is_not_final(env) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    stale = _abandon_upload(engine, fake, proposal_id, age_seconds=130, committed_remotely=False, spool=spool)
    fake.lookup_misses = 3
    from tests.conch_fakes import _error

    fake._upload = lambda request: _error(422, "INVALID_CONFIG", "Unsupported recording")
    response = http.post(f"{base(proposal_id)}/{stale.id}/reconcile")
    assert response.status_code == 422
    row = session_row(engine, stale.id)
    assert row.outcome == "unknown" and "Unsupported recording" in row.error and Path(row.spool_path).exists()


def test_credential_refusal_keeps_the_recording_recoverable(env) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    from tests.conch_fakes import _error

    original = fake._upload
    fake._upload = lambda request: _error(401, "UNAUTHORIZED", "Bad token")
    response = upload(http, proposal_id)
    assert response.status_code == 502 and response.json()["detail"] == "Conch rejected Proposer's credentials"
    (row,) = rows(engine)
    assert row.outcome == "unknown" and row.error == "Conch rejected Proposer's credentials"
    assert Path(row.spool_path).exists()

    fake._upload = original  # credentials fixed: reconcile looks up, then retransmits the kept spool
    fake.lookup_misses = 3
    done = http.post(f"{base(proposal_id)}/{row.id}/reconcile")
    assert done.status_code == 200 and done.json()["outcome"] == "submitted" and spooled(spool) == []


def test_conflict_lookup_failure_keeps_unknown_and_spool(env) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    fake.drop_upload_response = True
    created = upload(http, proposal_id).json()
    fake.drop_upload_response = False
    (row,) = rows(engine)
    Path(row.spool_path).write_bytes(WAV + b"-altered")
    fake.lookup_misses, fake.lookup_error = 3, 503  # the final lookup after the conflict fails

    response = http.post(f"{base(proposal_id)}/{created['id']}/reconcile")
    assert response.status_code == 503
    (row,) = rows(engine)
    assert row.outcome == "unknown" and Path(row.spool_path).exists()


def test_conflict_whose_job_is_mapped_elsewhere_reports_already_mapped(env) -> None:
    http, engine, fake, _, spool = env
    proposal_id = make_proposal(engine)
    fake.drop_upload_response = True
    created = upload(http, proposal_id).json()
    fake.drop_upload_response = False
    (row,) = rows(engine)
    job_id = list(fake.jobs)[0]
    with Session(engine) as session:
        session.add(ConchSubmission(proposal_id=proposal_id, proposal_ref=proposal_id, service_id="conch",
                                    submission_key=str(uuid4()), filename="b.wav", content_type="audio/wav",
                                    size_bytes=1, sha256="b" * 64, outcome="submitted", job_id=job_id))
        session.commit()
    Path(row.spool_path).write_bytes(WAV + b"-altered")
    fake.lookup_misses = 3

    response = http.post(f"{base(proposal_id)}/{created['id']}/reconcile")
    assert response.status_code == 409
    assert response.json()["detail"] == conch_submissions.ALREADY_MAPPED
    row = session_row(engine, row.id)
    assert row.outcome == "unknown" and row.error == conch_submissions.ALREADY_MAPPED
