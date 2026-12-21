"""The setup model gateway must stop before decoding oversized or compressed replies."""

import gzip
import json

import httpx
import pytest
from pydantic import BaseModel
from sqlmodel import Session, select

from app.core import db
from app.core.config import get_settings
from app.models.llm_call import LlmCall
from app.services import hermes_client as client


class Answer(BaseModel):
    value: str


class Probe(httpx.SyncByteStream):
    """Fail if the HTTP client reads any further than the expected stopping point."""

    def __init__(self, *chunks, complete=False):
        self.chunks = chunks
        self.complete = complete
        self.closed = False

    def __iter__(self):
        yield from self.chunks
        if not self.complete:
            pytest.fail("Read past the response limit")

    def close(self):
        self.closed = True


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(get_settings(), "hermes_api_base", "http://hermes.test:8642")
    monkeypatch.setattr(client, "get_hermes_api_key", lambda: "fixture-key")
    requests = []
    replies = []

    def serve(request):
        requests.append(request)
        return replies.pop(0)

    def ask(profile="setup-extractor"):
        return client.chat_json(profile, "instructions", "source", Answer, timeout=5,
                                transport=httpx.MockTransport(serve))

    return ask, requests, replies


def completion(content):
    return json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}).encode()


def ledger():
    with Session(db.engine) as session:
        return session.exec(select(LlmCall).order_by(LlmCall.started_at)).all()


@pytest.mark.parametrize("status", [200, 502])
@pytest.mark.parametrize("declared", [None, "1", "9999999"])
def test_size_checked_before_json_on_success_and_error(gateway, status, declared, monkeypatch):
    ask, requests, replies = gateway
    headers = {"Content-Length": declared} if declared else {}
    stream = Probe() if declared == "9999999" else Probe(b"private", b"x" * (1024 * 1024 - 6))
    replies.append(httpx.Response(status, headers=headers, stream=stream))
    monkeypatch.setattr(httpx.Response, "json", lambda *_: pytest.fail("Decoded rejected reply"))
    with pytest.raises(client.HermesError, match="byte limit") as error:
        ask()
    assert stream.closed and len(requests) == 1
    assert requests[0].headers["accept-encoding"] == "identity"
    (row,) = ledger()
    assert row.outcome == error.value.outcome == client.OUTCOME_BAD_SHAPE
    assert "private" not in row.error and "private" not in str(error.value)


def test_compressed_setup_reply_refused_without_reading(gateway):
    ask, _, replies = gateway
    stream = Probe()
    replies.append(httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream))
    with pytest.raises(client.HermesError, match="encoding"):
        ask()
    assert stream.closed


def test_wait_and_correction_retry_keep_same_session_and_bound_each_reply(gateway, monkeypatch):
    ask, requests, replies = gateway
    sleeps = []
    monkeypatch.setattr(client.time, "sleep", sleeps.append)
    limited = Probe()
    body = completion('{"value":"ok"}').ljust(1024 * 1024)
    replies.extend([httpx.Response(429, headers={"Retry-After": "2"}, stream=limited),
                    httpx.Response(200, content=completion("{}")),
                    httpx.Response(200, stream=Probe(body[:32], body[32:], complete=True))])
    assert ask() == Answer(value="ok")
    assert limited.closed and sleeps == [2] and len(requests) == 3
    assert all(request.headers["accept-encoding"] == "identity" for request in requests)
    assert len({request.headers["x-hermes-session-id"] for request in requests}) == 1


def test_bounded_error_keeps_gateway_failure_and_redaction(gateway):
    ask, _, replies = gateway
    body = json.dumps({"error": {"code": "agent_incomplete", "message": "Bearer fixture-key"}}).encode()
    replies.append(httpx.Response(502, stream=Probe(body, complete=True)))
    with pytest.raises(client.HermesError, match="REDACTED") as error:
        ask()
    (row,) = ledger()
    assert row.outcome == error.value.outcome == client.OUTCOME_GATEWAY_ERROR
    assert "fixture-key" not in row.error and "fixture-key" not in str(error.value)


def test_other_profiles_keep_regular_httpx_decoding(gateway):
    ask, requests, replies = gateway
    body = completion('{"value":"ok"}').ljust(1024 * 1024 + 1)
    replies.append(httpx.Response(200, headers={"Content-Encoding": "gzip"},
                                  stream=Probe(gzip.compress(body), complete=True)))
    assert ask("proposal-writer") == Answer(value="ok")
    assert "gzip" in requests[0].headers["accept-encoding"]
