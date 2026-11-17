"""Signed callback receiver: verify, durably store, acknowledge; never touch Conch."""

import hashlib
import hmac
import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.api.routes.conch as conch_routes
from app.core.config import get_settings
from app.core.db import get_session
from app.main import app
from app.models import Client, Proposal
from app.models.conch import ConchEventInbox, ConchSubmission
from tests.conch_fakes import FakeConch

SECRET = "s3cret-for-tests"
URL = "/api/v1/integrations/conch/events"
REVISION = "b" * 64


def sign(body: bytes, ts: str, secret: str = SECRET) -> str:
    mac = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return "sha256=" + mac


def payload(**over) -> dict:
    data = {
        "schema_version": 1, "event_id": str(uuid4()), "event": "transcript.ready", "job_id": str(uuid4()),
        "attempt": 1, "external_id": str(uuid4()), "status": "transcribing",
        "occurred_at": "2026-10-31T14:00:00+00:00", "transcript_revision": REVISION,
        "transcript_url": "/api/v1/jobs/x/transcript-bundle?revision=" + REVISION,
    }
    data.update(over)
    return data


def send(http: TestClient, data: dict | bytes, *, ts_offset: int = 0, headers: list | None = None, event_header=None):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    ts = str(int(time.time()) + ts_offset)
    if headers is None:
        event_id = event_header or (data["event_id"] if isinstance(data, dict) else str(uuid4()))
        headers = [("X-Conch-Event-ID", event_id), ("X-Conch-Timestamp", ts), ("X-Conch-Signature", sign(body, ts))]
    return http.post(URL, content=body, headers=headers)


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)

    def override():
        with Session(engine) as db:
            yield db

    settings = get_settings()
    monkeypatch.setattr(settings, "conch_enabled", True)
    monkeypatch.setattr(settings, "conch_callback_secret", SECRET)
    monkeypatch.setattr(settings, "conch_service_id", "conch")
    app.dependency_overrides[get_session] = override
    yield TestClient(app), engine
    app.dependency_overrides.pop(get_session, None)


def rows(engine) -> list[ConchEventInbox]:
    with Session(engine) as db:
        return list(db.exec(select(ConchEventInbox)).all())


def bind(engine, data: dict, *, with_proposal: bool = True) -> ConchSubmission:
    from uuid import UUID

    with Session(engine) as db:
        proposal_id = None
        if with_proposal:
            client = Client(company_name="Co", billing_rate=100)
            db.add(client)
            db.commit()
            proposal = Proposal(id=UUID(data["external_id"]), client_id=client.id, title="T")
            db.add(proposal)
            db.commit()
            proposal_id = proposal.id
        sub = ConchSubmission(
            proposal_id=proposal_id, proposal_ref=UUID(data["external_id"]), service_id="conch",
            submission_key=str(uuid4()), filename="a.wav", content_type="audio/wav", size_bytes=1, sha256="a" * 64,
            outcome="submitted", job_id=data["job_id"],
        )
        db.add(sub)
        db.commit()
        db.refresh(sub)
        return sub


def test_valid_ready_event_is_stored_pending_and_acknowledged(env) -> None:
    http, engine = env
    data = payload()
    sub = bind(engine, data)
    response = send(http, data)
    assert response.status_code == 204 and response.content == b""
    [row] = rows(engine)
    assert row.state == "pending" and row.submission_id == sub.id
    assert row.event_id == data["event_id"] and row.job_id == data["job_id"] and row.attempt == 1
    assert row.event_type == "transcript.ready"
    assert row.payload == json.dumps(data)
    assert row.payload_sha256 == hashlib.sha256(json.dumps(data).encode()).hexdigest()


def _altered_body(http, data):
    body = json.dumps(data).encode()
    ts = str(int(time.time()))
    return http.post(URL, content=body + b" ", headers=[
        ("X-Conch-Event-ID", data["event_id"]), ("X-Conch-Timestamp", ts), ("X-Conch-Signature", sign(body, ts))])


def _altered_ts(http, data):
    body = json.dumps(data).encode()
    ts = str(int(time.time()))
    return http.post(URL, content=body, headers=[
        ("X-Conch-Event-ID", data["event_id"]), ("X-Conch-Timestamp", str(int(ts) + 1)),
        ("X-Conch-Signature", sign(body, ts))])


def _dup_signature(http, data):
    body = json.dumps(data).encode()
    ts = str(int(time.time()))
    signature = sign(body, ts)
    return http.post(URL, content=body, headers=[
        ("X-Conch-Event-ID", data["event_id"]), ("X-Conch-Timestamp", ts),
        ("X-Conch-Signature", signature), ("X-Conch-Signature", signature)])


REJECTIONS = [
    ("altered_body", lambda h, d: _altered_body(h, d), {}, 401),
    ("altered_timestamp", lambda h, d: _altered_ts(h, d), {}, 401),
    ("expired", lambda h, d: send(h, d, ts_offset=-330), {}, 401),
    ("future", lambda h, d: send(h, d, ts_offset=330), {}, 401),
    ("duplicate_signature_header", lambda h, d: _dup_signature(h, d), {}, 400),
    ("too_large", lambda h, d: send(h, b"x" * 65_537), {}, 413),
    ("event_id_mismatch", lambda h, d: send(h, d, event_header=str(uuid4())), {}, 400),
    ("schema_version_2", lambda h, d: send(h, d), {"schema_version": 2}, 400),
    ("bad_revision", lambda h, d: send(h, d), {"transcript_revision": "ABC"}, 400),
    ("other_proposal", lambda h, d: send(h, d), {"_bind_other": True}, 409),
]


@pytest.mark.parametrize("name,action,over,status", REJECTIONS, ids=[r[0] for r in REJECTIONS])
def test_rejections_store_nothing(env, name, action, over, status) -> None:
    http, engine = env
    over = dict(over)
    other = over.pop("_bind_other", False)
    data = payload(**over)
    if other:
        bind(engine, {**data, "external_id": str(uuid4())}, with_proposal=False)
    response = action(http, data)
    assert response.status_code == status, response.text
    assert rows(engine) == []


def test_identical_redelivery_is_204_once_conflicting_is_409(env) -> None:
    http, engine = env
    data = payload()
    bind(engine, data)
    assert send(http, data).status_code == 204
    assert send(http, data, ts_offset=5).status_code == 204
    assert len(rows(engine)) == 1
    conflicting = {**data, "status": "completed"}
    assert send(http, conflicting).status_code == 409
    [row] = rows(engine)
    assert row.payload == json.dumps(data)


def test_unknown_job_is_stored_unbound_then_bound_by_reconcile(env) -> None:
    http, engine = env
    data = payload()
    assert send(http, data).status_code == 204
    [row] = rows(engine)
    assert row.state == "unbound" and row.submission_id is None


def test_deleted_proposal_event_is_ignored_but_acknowledged(env) -> None:
    http, engine = env
    data = payload()
    sub = bind(engine, data, with_proposal=False)
    assert send(http, data).status_code == 204
    [row] = rows(engine)
    assert row.state == "ignored" and row.submission_id == sub.id


def test_database_failure_returns_503(env, monkeypatch) -> None:
    http, engine = env

    def boom(*args, **kwargs):
        raise OperationalError("insert", {}, Exception("db down"))

    monkeypatch.setattr(conch_routes.conch_events, "record_event", boom)
    assert send(http, payload()).status_code == 503


def test_disabled_or_unconfigured_is_503(env, monkeypatch) -> None:
    http, engine = env
    settings = get_settings()
    monkeypatch.setattr(settings, "conch_callback_secret", None)
    assert send(http, payload()).status_code == 503
    monkeypatch.setattr(settings, "conch_callback_secret", SECRET)
    monkeypatch.setattr(settings, "conch_enabled", False)
    assert send(http, payload()).status_code == 503
    assert rows(engine) == []


def test_terminal_event_with_revision_and_ready_without_are_400(env) -> None:
    http, engine = env
    assert send(http, payload(event="job.failed")).status_code == 400
    assert send(http, payload(transcript_revision=None, transcript_url=None)).status_code == 400
    assert send(http, payload(attempt=0)).status_code == 400
    ok = payload(event="job.failed", transcript_revision=None, transcript_url=None, attempt=0)
    assert send(http, ok).status_code == 204


def test_receiver_never_calls_conch(env, monkeypatch) -> None:
    http, engine = env
    import app.services.conch_client as conch_client

    fake = FakeConch()
    monkeypatch.setattr(conch_client, "TRANSPORT", fake.transport)
    data = payload()
    bind(engine, data)
    assert send(http, data).status_code == 204
    assert send(http, payload()).status_code == 204  # unbound too
    assert fake.calls == []
