"""WS14: the two recording sites, hermes_client._complete (chat_text / chat_json) and HermesTransport.review."""

import json
import time
from types import SimpleNamespace

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core import db
from app.core.config import get_settings
from app.models.llm_call import LlmCall
from app.services import hermes_client, llm_ledger
from app.services.adversarial import transport as t
from app.schemas.adversarial import PanelConfig
from app.services.adversarial.packet import canonical
from app.services.hermes_client import HermesError, HermesMessageTooLarge, chat_json, chat_text

USAGE = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}


class Reply(BaseModel):
    answer: str


@pytest.fixture
def ledger_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "engine", engine)
    return engine


@pytest.fixture
def gateway(monkeypatch, ledger_db):
    monkeypatch.setattr(get_settings(), "hermes_api_base", "http://hermes.test:8642")
    monkeypatch.setattr(hermes_client, "get_hermes_api_key", lambda: "secret-key")
    sent = []

    def serve(replies):
        queue = list(replies)

        def handler(request):
            sent.append(request)
            reply = queue.pop(0)
            if isinstance(reply, Exception):
                raise reply
            if isinstance(reply, httpx.Response):
                return reply
            return httpx.Response(200, json=reply)

        return httpx.MockTransport(handler)

    serve.sent = sent
    return serve


def ok(content, **extra):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}], **extra}


def rows(engine):
    with Session(engine) as s:
        return list(s.exec(select(LlmCall).order_by(LlmCall.started_at)).all())


def test_chat_json_one_row(gateway, ledger_db):
    result = chat_json("art-director", "s", "u", Reply, timeout=5,
                       transport=gateway([ok('{"answer": "x"}', usage=USAGE)]))
    assert result.answer == "x"
    (row,) = rows(ledger_db)
    assert (row.outcome, row.http_status, row.profile, row.usage_source) == ("ok", 200, "art-director", "gateway")
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (100, 50, 150)
    assert row.requested_model == get_settings().hermes_model_alias
    assert row.request_chars == 2 and row.response_chars == len('{"answer": "x"}')


def test_chat_json_retry_two_rows(gateway, ledger_db):
    chat_json("art-director", "s", "u", Reply, timeout=5,
              transport=gateway([ok('{"wrong": 1}', usage=USAGE), ok('{"answer": "y"}', usage=USAGE)]))
    assert [r.outcome for r in rows(ledger_db)] == ["ok", "ok"]


def test_chat_json_timeout_row(gateway, ledger_db):
    with pytest.raises(HermesError):
        chat_json("art-director", "s", "u", Reply, timeout=5, transport=gateway([httpx.ReadTimeout("slow")]))
    (row,) = rows(ledger_db)
    assert row.outcome == "timeout" and row.http_status is None and row.usage_source == "none"


def test_chat_text_one_row(gateway, ledger_db):
    reply = httpx.Response(200, json=ok("hello", runtime={"model": "claude-x"}), headers={"X-Hermes-Session-Id": "sess-1"})
    assert chat_text("proposal-writer", [{"role": "user", "content": "hi"}], timeout=5, transport=gateway([reply])) == "hello"
    (row,) = rows(ledger_db)
    assert (row.effective_model, row.session_id, row.outcome) == ("claude-x", "sess-1", "ok")


def test_chat_text_without_usage_records_none(gateway, ledger_db):
    chat_text("proposal-writer", [{"role": "user", "content": "hi"}], timeout=5, transport=gateway([ok("hello")]))
    (row,) = rows(ledger_db)
    assert row.usage_source == "none" and row.total_tokens is None and row.prompt_tokens is None


def test_chat_text_refusal_row(gateway, ledger_db):
    transport = gateway([])
    with pytest.raises(HermesMessageTooLarge):
        chat_text("proposal-writer", [{"role": "user", "content": "x" * 70_000}], timeout=5, transport=transport)
    (row,) = rows(ledger_db)
    assert (row.outcome, row.http_status) == ("refused", None) and row.request_chars == 70_000
    assert gateway.sent == []


def test_cap_boundary_on_chat_text(gateway, ledger_db, monkeypatch):
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", 100)
    chat_text("proposal-writer", [{"role": "user", "content": "x" * 100}], timeout=5, transport=gateway([ok("fine")]))
    assert len(gateway.sent) == 1 and len(json.loads(gateway.sent[0].content)["messages"][0]["content"]) == 100
    with pytest.raises(HermesMessageTooLarge):
        chat_text("proposal-writer", [{"role": "user", "content": "x" * 101}], timeout=5, transport=gateway([]))
    assert len(gateway.sent) == 1
    assert [r.outcome for r in rows(ledger_db)] == ["ok", "refused"]


def test_parse_failure_after_response_records_ok_http(gateway, ledger_db):
    with pytest.raises(HermesError, match="invalid JSON twice"):
        chat_json("art-director", "s", "u", Reply, timeout=5, transport=gateway([ok("no json"), ok("still none")]))
    assert [(r.outcome, r.http_status) for r in rows(ledger_db)] == [("ok", 200), ("ok", 200)]


def test_handle_closed_on_every_path(gateway, ledger_db, monkeypatch):
    msg = [{"role": "user", "content": "hi"}]
    assert chat_text("proposal-writer", msg, timeout=5, transport=gateway([ok("fine")])) == "fine"
    assert llm_ledger.current_handle() is None
    for reply in (httpx.Response(500), httpx.ReadTimeout("slow"), httpx.Response(200, text="not json"),
                  {"choices": []}, ok("cut", ) | {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}]}):
        with pytest.raises(HermesError):
            chat_text("proposal-writer", msg, timeout=5, transport=gateway([reply]))
        assert llm_ledger.current_handle() is None
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", 1)
    with pytest.raises(HermesMessageTooLarge):
        chat_text("proposal-writer", msg, timeout=5, transport=gateway([]))
    assert llm_ledger.current_handle() is None
    outcomes = [r.outcome for r in rows(ledger_db)]
    # ok; HTTP 500; timeout; a body that is not JSON; no choices; a "length" stop with none of the gateway's flags; refused
    assert outcomes == ["ok", "http_error", "timeout", "bad_shape", "bad_shape", "bad_shape", "refused"]
    assert rows(ledger_db)[1].http_status == 500


@pytest.fixture
def review_env(tmp_path, monkeypatch, ledger_db):
    cfg = PanelConfig()
    reviewer = cfg.reviewers[0]
    manifest = tmp_path / "profiles.json"
    manifest.write_text(canonical({"verified_at": time.time(), "profiles": {reviewer.profile: dict(
        model=reviewer.expected_model, context_tokens=32768, tools_enabled=False, memory_enabled=False,
        fallback_enabled=False, config_sha256="c", persona_sha256="p")}}))
    monkeypatch.setattr(t, "get_settings", lambda: SimpleNamespace(
        hermes_api_base="http://gateway", hermes_model_alias="hermes-agent", hermes_review_manifest_file=str(manifest)))
    monkeypatch.setattr(t, "get_hermes_api_key", lambda: "k")
    transport = t.HermesTransport(cfg)
    packet = {"packet_sha256": "fixed", "documents": [{"document_id": "proposal", "text": "Acme"}]}
    return transport, reviewer, packet


def fake_request(reviewer, post):
    def call(url, body=None, headers=None):
        if url.endswith("/models"):
            return {"data": [{"id": "hermes-agent"}]}, {}
        if url.endswith("/toolsets"):
            return {"data": []}, {}
        return post()
    return call


def test_review_row_split(review_env, ledger_db, monkeypatch):
    transport, reviewer, packet = review_env
    reply = {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
             "runtime": {"model": reviewer.expected_model}, "usage": USAGE}
    monkeypatch.setattr(transport, "_request", fake_request(reviewer, lambda: (reply, {"X-Hermes-Session-Id": "s-9"})))
    attestation = transport.preflight(reviewer)
    with llm_ledger.attribution("review.attempt"):
        out = transport.review(reviewer, packet, "attempt-1", attestation)
    assert out[2] == USAGE
    (row,) = rows(ledger_db)  # the preflight GETs are not ledgered
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (100, 50, 150)
    assert (row.idempotency_key, row.caller, row.outcome, row.http_status) == ("attempt-1", "review.attempt", "ok", 200)
    assert (row.profile, row.effective_model, row.session_id) == (reviewer.profile, reviewer.expected_model, "s-9")
    assert llm_ledger.current_handle() is None


def test_review_uncertain_row(review_env, ledger_db, monkeypatch):
    transport, reviewer, packet = review_env

    def boom():
        raise t.UncertainExecution("unknown outcome")

    monkeypatch.setattr(transport, "_request", fake_request(reviewer, boom))
    attestation = transport.preflight(reviewer)
    with pytest.raises(t.UncertainExecution):
        transport.review(reviewer, packet, "attempt-2", attestation)
    (row,) = rows(ledger_db)
    assert row.outcome == "uncertain" and row.idempotency_key == "attempt-2"
    assert llm_ledger.current_handle() is None


def test_review_incomplete_output_row_keeps_usage(review_env, ledger_db, monkeypatch):
    transport, reviewer, packet = review_env
    reply = {"choices": [{"finish_reason": "length", "message": {"content": "{"}}], "usage": USAGE}
    monkeypatch.setattr(transport, "_request", fake_request(reviewer, lambda: (reply, {})))
    attestation = transport.preflight(reviewer)
    with pytest.raises(t.TransportError):
        transport.review(reviewer, packet, "attempt-3", attestation)
    (row,) = rows(ledger_db)
    assert (row.outcome, row.http_status, row.total_tokens) == ("error", 200, 150)
    assert llm_ledger.current_handle() is None
