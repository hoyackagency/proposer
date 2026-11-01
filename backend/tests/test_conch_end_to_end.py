"""One backend flow, end to end (Task 10): upload held -> explicit start -> signed callback -> worker import ->
review and include -> definition preview -> snapshot -> Generate twice. Conch is FakeConch, the writer is stubbed."""

import json
import time
from uuid import UUID, uuid4

from sqlmodel import Session, select

import app.services.proposal_writer_service as pws
from app.core.config import get_settings
from app.models import AgentRun
from app.services import conch_inbox_worker as worker
from app.services.conch_client import ConchClient
from datetime import datetime, timezone
from tests.conch_fakes import make_bundle
from tests.test_conch_callbacks import SECRET, URL, sign
from tests.test_conch_submissions import WAV, base, env, job_calls, make_proposal, upload  # noqa: F401  (env fixture)
from tests.test_source_backed_generation import REQUIREMENT, Capture, _writer_mocks, generate, snapshot_via_api


def test_upload_approve_callback_import_review_generate_twice(env, monkeypatch) -> None:
    http, engine, fake, _, _ = env
    settings = get_settings()
    monkeypatch.setattr(settings, "conch_api_token", "test-token")
    monkeypatch.setattr(settings, "conch_base_url", "http://conch.test")
    _writer_mocks(monkeypatch)
    capture = Capture()
    monkeypatch.setattr(pws, "_run_writer_tasks", capture)
    proposal_id = make_proposal(engine)
    proposal_base = f"/api/v1/proposals/{proposal_id}"

    # 1. Upload: held, nothing started.
    created = upload(http, proposal_id, title="Kickoff call")
    assert created.status_code == 201, created.text
    submission = created.json()
    assert submission["execution_state"] == "held" and submission["attempt"] == 1
    assert not job_calls(fake, "/start")

    # 2. Explicit, attempt-bound approval.
    started = http.post(f"{base(proposal_id)}/{submission['id']}/start", json={"attempt": 1, "approved": True})
    assert started.status_code == 200, started.text
    assert started.json()["execution_state"] == "queued"

    # 3. Conch publishes a 401-utterance bundle and posts the signed transcript.ready callback.
    job_id = submission["job_id"]
    bundle = fake.publish(make_bundle(job_id, attempt=1, utterances=401, last_text=REQUIREMENT))
    event = {"schema_version": 1, "event_id": str(uuid4()), "event": "transcript.ready", "job_id": job_id,
             "attempt": 1, "external_id": str(proposal_id), "status": "transcribing",
             "occurred_at": "2026-10-31T14:00:00+00:00", "transcript_revision": bundle["revision"],
             "transcript_url": f"/api/v1/jobs/{job_id}/transcript-bundle?revision={bundle['revision']}"}
    body = json.dumps(event).encode()
    ts = str(int(time.time()))
    callback = http.post(URL, content=body, headers={"X-Conch-Event-ID": event["event_id"], "X-Conch-Timestamp": ts,
                                                     "X-Conch-Signature": sign(body, ts)})
    assert callback.status_code == 204, callback.text
    assert not [r for r in fake.requests if r.url.path.endswith("/transcript-bundle")]  # receipt never fetches

    # 4. The worker imports the full transcript as an unselected, unreviewed source.
    now = datetime.now(timezone.utc)
    client = ConchClient(settings, transport=fake.transport)
    event_id = worker.claim_next(engine, "e2e-worker", now)
    assert event_id is not None
    worker.process_event(engine, event_id, client, now)
    [source] = http.get(f"{proposal_base}/sources").json()
    assert source["selected"] is False and source["reviewed_at"] is None and source["revision"] == bundle["revision"]
    assert len(source["text"].splitlines()) == 401 and source["text"].endswith(REQUIREMENT)

    # 5. Review, include, and add a note.
    patched = http.patch(f"{proposal_base}/sources/{source['id']}", json={"reviewed": True, "selected": True})
    assert patched.status_code == 200, patched.text
    note = http.post(f"{proposal_base}/sources/notes", json={"title": "Owner note", "text": "Budget is flexible."})
    assert note.status_code == 201, note.text
    http.patch(f"{proposal_base}/sources/{note.json()['id']}", json={"selected": True, "reviewed": True})

    # 6. The definition preview carries the last requirement; snapshot it and Generate.
    preview = http.get(f"{proposal_base}/definition").json()
    assert REQUIREMENT in preview["text"] and "Budget is flexible." in preview["text"]
    first_snapshot = snapshot_via_api(http, proposal_id)
    first = generate(http, proposal_id, definition_snapshot_id=first_snapshot["id"], force_llm=True)
    assert first.status_code == 200, first.text
    assert capture.contexts[UUID(first.json()["id"])].count(REQUIREMENT) == 1

    # 7. A new snapshot and a second Generate still carry the requirement exactly once.
    second_snapshot = snapshot_via_api(http, proposal_id)
    assert second_snapshot["id"] != first_snapshot["id"]
    second = generate(http, proposal_id, definition_snapshot_id=second_snapshot["id"], force_llm=True)
    assert second.status_code == 200, second.text
    assert capture.contexts[UUID(second.json()["id"])].count(REQUIREMENT) == 1
    with Session(engine) as session:
        assert len(session.exec(select(AgentRun)).all()) == 2

    # 8. A refresh restores the same state.
    [listed] = http.get(base(proposal_id)).json()
    assert listed["id"] == submission["id"] and listed["import_state"] != "none" and listed["transcript_source_ids"] == [source["id"]]
    sources = http.get(f"{proposal_base}/sources").json()
    assert {s["title"]: s["selected"] for s in sources}["Owner note"] is True
    assert next(s for s in sources if s["id"] == source["id"])["selected"] is True

    # 9. Exactly one /start, never /retry.
    assert len(job_calls(fake, "/start")) == 1 and not job_calls(fake, "/retry")
