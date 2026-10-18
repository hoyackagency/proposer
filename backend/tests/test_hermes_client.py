"""The shared Hermes JSON client (WS5): profile route, bearer key, one validation retry, plain errors."""

import json

import httpx
import pytest
from pydantic import BaseModel

from app.core.config import get_settings
from app.services import hermes_client
from app.services.hermes_client import HermesError, chat_json


class Reply(BaseModel):
    answer: str


def completion(content: str, finish: str = "stop") -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}]}


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(get_settings(), "hermes_api_base", "http://hermes.test:8642")
    monkeypatch.setattr(hermes_client, "get_hermes_api_key", lambda: "secret-key")
    calls: list[httpx.Request] = []

    def serve(replies):
        queue = list(replies)

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            reply = queue.pop(0)
            if isinstance(reply, Exception):
                raise reply
            if isinstance(reply, httpx.Response):
                return reply
            return httpx.Response(200, json=reply)

        return httpx.MockTransport(handler)

    return serve, calls


def test_posts_to_the_profile_route_with_bearer_key(gateway) -> None:
    serve, calls = gateway
    result = chat_json("art-director", "sys", "usr", Reply, timeout=5, transport=serve([completion('Sure: {"answer": "yes"}')]))
    assert result == Reply(answer="yes")
    request = calls[0]
    assert str(request.url) == "http://hermes.test:8642/p/art-director/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer secret-key"
    body = json.loads(request.content)
    assert body["model"] == get_settings().hermes_model_alias and body["tools"] == [] and body["tool_choice"] == "none"
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


def test_default_profile_uses_the_root_route(gateway) -> None:
    serve, calls = gateway
    chat_json("default", "s", "u", Reply, timeout=5, transport=serve([completion('{"answer": "x"}')]))
    assert str(calls[0].url) == "http://hermes.test:8642/v1/chat/completions"


def test_invalid_json_is_retried_once_with_the_problem(gateway) -> None:
    serve, calls = gateway
    result = chat_json("art-director", "s", "u", Reply, timeout=5,
                       transport=serve([completion('{"wrong": 1}'), completion('{"answer": "fixed"}')]))
    assert result.answer == "fixed" and len(calls) == 2
    retry = json.loads(calls[1].content)["messages"]
    assert [m["role"] for m in retry] == ["system", "user", "assistant", "user"]
    assert "not valid" in retry[-1]["content"]


def test_invalid_json_twice_raises(gateway) -> None:
    serve, _ = gateway
    with pytest.raises(HermesError, match="invalid JSON twice"):
        chat_json("art-director", "s", "u", Reply, timeout=5, transport=serve([completion("no json"), completion("still none")]))


@pytest.mark.parametrize("reply, message", [
    (httpx.Response(401, text="nope"), "HTTP 401"),
    (httpx.ReadTimeout("slow"), "timeout"),
    (httpx.ConnectError("down"), "unreachable"),
    (completion('{"answer": "x"}', finish="length"), "stopped early"),
    ({"unexpected": True}, "unexpected response shape"),
])
def test_failures_raise_plain_messages_without_the_key(gateway, reply, message) -> None:
    serve, _ = gateway
    with pytest.raises(HermesError, match=message) as info:
        chat_json("art-director", "s", "u", Reply, timeout=5, transport=serve([reply]))
    assert "secret-key" not in str(info.value)


def test_missing_key_and_bad_profile_fail_before_any_call(gateway, monkeypatch) -> None:
    serve, calls = gateway
    with pytest.raises(HermesError, match="Invalid Hermes profile"):
        chat_json("../etc", "s", "u", Reply, timeout=5, transport=serve([]))
    monkeypatch.setattr(hermes_client, "get_hermes_api_key", lambda: None)
    with pytest.raises(HermesError, match="credential"):
        chat_json("art-director", "s", "u", Reply, timeout=5, transport=serve([]))
    assert calls == []


def models(*ids):
    return {"data": [{"id": i} for i in ids]}


def toolsets(*enabled):
    return {"data": [{"name": f"tool{i}", "enabled": flag} for i, flag in enumerate(enabled)]}


def test_preflight_returns_the_alias_of_a_tool_less_profile(gateway) -> None:
    serve, calls = gateway
    alias = hermes_client.preflight("art-director", transport=serve([models("art-director"), toolsets(False, False)]))
    assert alias == "art-director"
    assert [str(c.url) for c in calls] == [
        "http://hermes.test:8642/p/art-director/v1/models",
        "http://hermes.test:8642/p/art-director/v1/toolsets",
    ]
    assert calls[0].headers["authorization"] == "Bearer secret-key"


@pytest.mark.parametrize("replies, message", [
    ([httpx.Response(404, text="unknown profile")], "is not served by the gateway"),
    ([httpx.Response(401, text="nope")], "rejected the credential"),
    ([httpx.Response(500, text="boom")], "HTTP 500"),
    ([models("p"), toolsets(False, True)], "has tools enabled"),
    ([models("p"), {"data": ["terminal"]}], "has tools enabled"),
    ([models("p"), {"unexpected": True}], "did not report its toolsets"),
    ([{"data": []}], "advertises no model"),
    ([{"data": None}], "advertises no model"),
    ([{"data": 5}], "advertises no model"),
    ([httpx.ConnectError("down")], "unreachable"),
    ([httpx.ReadTimeout("slow")], "timeout"),
])
def test_preflight_failures_are_plain_and_keyless(gateway, replies, message) -> None:
    serve, _ = gateway
    with pytest.raises(HermesError, match=message) as info:
        hermes_client.preflight("p", transport=serve(replies))
    assert "secret-key" not in str(info.value)


def test_preflight_needs_the_key_and_a_valid_profile(gateway, monkeypatch) -> None:
    serve, calls = gateway
    with pytest.raises(HermesError, match="Invalid Hermes profile"):
        hermes_client.preflight("../etc", transport=serve([]))
    monkeypatch.setattr(hermes_client, "get_hermes_api_key", lambda: None)
    with pytest.raises(HermesError, match="credential"):
        hermes_client.preflight("p", transport=serve([]))
    assert calls == []


def test_redact_removes_the_key_and_credential_shapes(gateway) -> None:
    text = "Error code: 401 - Bearer secret-key rejected; api_key=sk-live-1 token: abc; secret-key again"
    out = hermes_client.redact(text)
    assert "secret-key" not in out and "sk-live-1" not in out and "abc" not in out
    assert out.count("[REDACTED]") >= 3
