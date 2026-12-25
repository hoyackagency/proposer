"""Conch REST client, capability preflight and its route (Task 1)."""

from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import app
from app.services import conch_client
from app.services.conch_client import ConchClient, ConchError, preflight
from tests.conch_fakes import FakeConch, default_capabilities, make_bundle


def _settings(**over) -> Settings:
    values = {"conch_enabled": True, "conch_base_url": "http://conch.test", "conch_api_token": "t"}
    values.update(over)
    return Settings(_env_file=None, **values)


def _client(handler, **over) -> ConchClient:
    return ConchClient(_settings(**over), transport=httpx.MockTransport(handler))


def test_requests_carry_bearer_token_no_redirects_and_local_paths() -> None:
    job_id = str(uuid4())
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": job_id})

    client = _client(handler)
    assert client.get_job(job_id) == {"id": job_id}
    assert seen[0].headers["authorization"] == "Bearer t"
    assert str(seen[0].url) == f"http://conch.test/api/v1/jobs/{job_id}"

    def redirect(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"location": "http://evil.test/steal"})

    before = len(seen)
    with pytest.raises(ConchError) as caught:
        _client(redirect).get_job(job_id)
    assert caught.value.status == 302 and not caught.value.retryable
    assert len(seen) == before + 1  # the redirect target was never requested


def test_invalid_ids_never_reach_the_network() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={})

    client = _client(handler)
    with pytest.raises(ValueError):
        client.get_job("../x")
    with pytest.raises(ValueError):
        client.get_bundle(str(uuid4()), "ABC")
    with pytest.raises(ValueError):
        client.start_job("not-a-uuid", 1)
    assert calls == []


@pytest.mark.parametrize(
    ("status", "body", "code", "retryable"),
    [
        (409, {"detail": {"code": "TRANSCRIPT_NOT_READY", "message": "m"}}, "TRANSCRIPT_NOT_READY", True),
        (409, {"detail": {"code": "INVALID_STATE", "message": "m"}}, "INVALID_STATE", False),
        (422, {"detail": [{"loc": ["body"], "msg": "bad", "type": "value_error"}]}, None, False),
        (503, {"detail": "down"}, None, True),
    ],
)
def test_error_envelopes_both_shapes(status, body, code, retryable) -> None:
    client = _client(lambda request: httpx.Response(status, json=body))
    with pytest.raises(ConchError) as caught:
        client.get_job(str(uuid4()))
    assert caught.value.status == status
    assert caught.value.code == code
    assert caught.value.retryable is retryable
    assert "bad" not in caught.value.message  # validation detail text is not echoed


def test_transport_errors_are_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ConchError) as caught:
        _client(handler).capabilities()
    assert caught.value.status is None and caught.value.retryable


def test_lookup_submission_404_is_none() -> None:
    fake = FakeConch()
    client = ConchClient(_settings(), transport=fake.transport)
    assert client.lookup_submission("k-missing") is None
    job = fake.add_job()
    fake.submissions["k-1"] = job
    assert client.lookup_submission("k-1")["id"] == job["id"]


def test_bundle_over_cap_is_not_retryable() -> None:
    job_id = str(uuid4())
    bundle = make_bundle(job_id, last_text="x" * 1024)
    fake = FakeConch()
    fake.add_job(job_id)
    fake.publish(bundle)
    client = ConchClient(_settings(conch_max_bundle_bytes=100), transport=fake.transport)
    with pytest.raises(ConchError) as caught:
        client.get_bundle(job_id, bundle["revision"])
    assert caught.value.code == "BUNDLE_TOO_LARGE" and caught.value.retryable is False
    assert ConchClient(_settings(), transport=fake.transport).get_bundle(job_id, None) == bundle


def test_bundle_pinned_revision_missing_is_404_without_falling_back() -> None:
    job_id = str(uuid4())
    fake = FakeConch()
    fake.add_job(job_id)
    fake.publish(make_bundle(job_id))
    client = ConchClient(_settings(), transport=fake.transport)
    with pytest.raises(ConchError) as caught:
        client.get_bundle(job_id, "f" * 64)
    assert caught.value.status == 404


def test_submit_streams_the_file_with_the_frozen_fields(tmp_path) -> None:
    recording = tmp_path / "call.wav"
    recording.write_bytes(b"RIFF" + b"\0" * 2048)
    proposal_id = str(uuid4())
    fake = FakeConch()
    client = ConchClient(_settings(), transport=fake.transport)
    job = client.submit_job(key="k-1", path=recording, filename="call.wav", content_type="audio/wav",
                            external_id=proposal_id, title="Kickoff", language_hint="en", speaker_count_hint=3)
    assert job["external_id"] == proposal_id and job["execution_state"] == "held"
    request = fake.last_upload
    assert request.headers["idempotency-key"] == "k-1"
    body = request.content.decode("latin-1")
    for name, value in [("profile", "transcription"), ("defer_start", "true"), ("callback_target", "proposer"),
                        ("external_id", proposal_id), ("title", "Kickoff"), ("language_hint", "en"),
                        ("speaker_count_hint", "3")]:
        assert f'name="{name}"\r\n\r\n{value}\r\n' in body
    assert 'filename="call.wav"' in body
    # A replay with the same key returns the same job; nothing was started.
    again = client.submit_job(key="k-1", path=recording, filename="call.wav", content_type="audio/wav",
                              external_id=proposal_id, title="Kickoff", language_hint="en", speaker_count_hint=3)
    assert again["id"] == job["id"]
    assert [call for call in fake.calls if call[1].endswith("/start")] == []


def test_job_lifecycle_calls_mutate_the_fake_like_conch() -> None:
    fake = FakeConch()
    job = fake.add_job()
    client = ConchClient(_settings(), transport=fake.transport)
    assert client.start_job(job["id"], 1)["execution_state"] == "queued"
    assert client.start_job(job["id"], 1)["execution_state"] == "queued"  # same-attempt replay
    with pytest.raises(ConchError) as stale:
        client.start_job(job["id"], 2)
    assert stale.value.status == 409
    assert client.cancel_job(job["id"])["status"] == "cancelled"
    retried = client.retry_job(job["id"])
    assert retried["attempt"] == 2 and retried["execution_state"] == "held"


@pytest.mark.parametrize(
    "broken",
    [
        {"transcript_bundle_version": 2},
        {"profiles": ["full"]},
        {"explicit_start": False},
        {"callbacks": {"targets": ["someone-else"]}},
        {"callbacks": {"targets": []}},
    ],
)
def test_preflight_requires_v1_transcription_explicit_start_and_target(broken) -> None:
    fake = FakeConch()
    settings = _settings()
    client = ConchClient(settings, transport=fake.transport)
    good = preflight(client, settings)
    assert good.ok is True and good.error is None
    assert good.max_upload_bytes == default_capabilities()["max_upload_bytes"]
    assert good.approval_required is True
    fake.capabilities = {**default_capabilities(), **broken}
    result = preflight(client, settings)
    assert result.ok is False and result.error
    assert all(call[0] == "GET" for call in fake.calls)  # preflight only reads


@pytest.fixture
def route_client(monkeypatch):
    fake = FakeConch()
    monkeypatch.setattr(conch_client, "TRANSPORT", fake.transport)
    settings = get_settings()
    monkeypatch.setattr(settings, "conch_base_url", "http://conch.test")
    monkeypatch.setattr(settings, "conch_api_token", "t")
    return TestClient(app), fake, settings


def test_capabilities_route_disabled_makes_no_call(route_client, monkeypatch) -> None:
    client, fake, settings = route_client
    monkeypatch.setattr(settings, "conch_enabled", False)
    response = client.get("/api/v1/integrations/conch/capabilities")
    assert response.status_code == 200
    assert response.json() == {"enabled": False, "ok": False, "error": "Meeting recordings are not switched on yet.",
                               "max_upload_bytes": None, "approval_required": None}
    assert fake.calls == []


def test_capabilities_route_enabled_reports_limits(route_client, monkeypatch) -> None:
    client, fake, settings = route_client
    monkeypatch.setattr(settings, "conch_enabled", True)
    body = client.get("/api/v1/integrations/conch/capabilities").json()
    assert body["enabled"] is True and body["ok"] is True and body["error"] is None
    assert body["max_upload_bytes"] == default_capabilities()["max_upload_bytes"]
    assert body["approval_required"] is True
    assert fake.calls == [("GET", "/api/v1/capabilities")]


def test_capabilities_route_unreachable_is_ok_false(route_client, monkeypatch) -> None:
    client, fake, settings = route_client
    monkeypatch.setattr(settings, "conch_enabled", True)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(conch_client, "TRANSPORT", httpx.MockTransport(refuse))
    response = client.get("/api/v1/integrations/conch/capabilities")
    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is True and body["ok"] is False and body["error"]


def test_bundle_cap_applies_to_responses_without_content_length() -> None:
    def chunked(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=httpx.ByteStream(b"x" * 500))

    response = chunked(httpx.Request("GET", "http://conch.test"))
    assert "content-length" not in response.headers
    with pytest.raises(ConchError) as caught:
        _client(chunked, conch_max_bundle_bytes=100).get_bundle(str(uuid4()), None)
    assert caught.value.code == "BUNDLE_TOO_LARGE" and caught.value.retryable is False


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]"])
def test_lookup_submission_guards_non_object_json(body) -> None:
    client = _client(lambda request: httpx.Response(200, content=body))
    with pytest.raises(ConchError):
        client.lookup_submission("k-1")
