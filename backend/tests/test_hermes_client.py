"""The shared Hermes JSON client (WS5): profile route, bearer key, one validation retry, plain errors."""

import json
import time
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel
from sqlmodel import Session, select

from app.core import db
from app.core.config import get_settings
from app.models.llm_call import LlmCall
from app.services import hermes_client
from app.services.hermes_client import (
    UPSTREAM_MESSAGE_CAP,
    HermesError,
    HermesMessageTooLarge,
    chat_json,
    chat_text,
    check_message_sizes,
    manifest_cap,
    message_cap,
    message_text_length,
)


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


# --- the gateway message cap (WS9) ------------------------------------------------


def write_manifest(tmp_path: Path, monkeypatch, gateway: dict | None, age_seconds: float = 0) -> None:
    manifest = {"schema_version": "1.1", "verified_at": time.time() - age_seconds, "profiles": {}}
    if gateway is not None:
        manifest["gateway"] = gateway
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(path))


def test_message_text_length_mirrors_the_gateway_normaliser() -> None:
    assert message_text_length("abc") == 3
    assert message_text_length(None) == 0
    parts = [{"type": "text", "text": "ab"}, {"type": "image_url", "image_url": {"url": "x" * 50}}, "cd"]
    assert message_text_length(parts) == len("ab\ncd")


def test_message_cap_uses_a_fresh_manifest(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", None)
    write_manifest(tmp_path, monkeypatch, {"api_server_max_normalized_text_length": 1_048_576})
    assert message_cap() == (1_048_576, "manifest")


def test_message_cap_ignores_a_stale_manifest(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", None)
    write_manifest(tmp_path, monkeypatch, {"api_server_max_normalized_text_length": 1_048_576}, age_seconds=90_000)
    assert message_cap() == (UPSTREAM_MESSAGE_CAP, "default")


def test_message_cap_defaults_when_the_manifest_has_no_gateway_value(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", None)
    write_manifest(tmp_path, monkeypatch, {"api_server_max_normalized_text_length": None})
    assert message_cap() == (UPSTREAM_MESSAGE_CAP, "default")
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(tmp_path / "absent.json"))
    assert message_cap() == (UPSTREAM_MESSAGE_CAP, "default")


def test_override_can_only_lower_the_cap(tmp_path, monkeypatch) -> None:
    write_manifest(tmp_path, monkeypatch, {"api_server_max_normalized_text_length": 1_048_576})
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", 4_000_000)
    assert message_cap() == (1_048_576, "manifest")
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", 1_000)
    assert message_cap() == (1_000, "override")


def test_check_message_sizes_names_the_message_and_the_remedy() -> None:
    check_message_sizes([{"role": "user", "content": "x" * 100}], cap=100)  # at the cap is fine
    with pytest.raises(HermesMessageTooLarge) as excinfo:
        check_message_sizes([{"role": "system", "content": "s"}, {"role": "user", "content": "x" * 101}], cap=100)
    text = str(excinfo.value)
    assert "user message #2" in text and "101" in text and "100" in text
    assert "MAX_NORMALIZED_TEXT_LENGTH" in text and "x" * 20 not in text
    assert hermes_client.MESSAGE_CAP_REMEDY in text  # the one remedy sentence every cap refusal ends with
    assert "cap source" not in text  # a bare cap has no known source


def test_check_message_sizes_names_the_cap_source_when_known(monkeypatch) -> None:
    # (F8) A caller that read message_cap() passes the source along ...
    with pytest.raises(HermesMessageTooLarge) as excinfo:
        check_message_sizes([{"role": "user", "content": "x" * 101}], cap=100, source="manifest")
    assert str(excinfo.value).endswith(" (cap source: manifest)")
    # ... and a check that derives the cap itself reports where it came from.
    monkeypatch.setattr(hermes_client, "message_cap", lambda: (50, "override"))
    with pytest.raises(HermesMessageTooLarge, match=r"passes at most 50 characters.*\(cap source: override\)$"):
        check_message_sizes("u" * 51)


def test_manifest_cap_reports_the_manifest_state(tmp_path, monkeypatch) -> None:
    # (F8) The health route shows this state beside the cap, so a default cap can be told apart from a lost one.
    write_manifest(tmp_path, monkeypatch, {"api_server_max_normalized_text_length": 1_048_576})
    assert manifest_cap() == (1_048_576, "fresh")
    write_manifest(tmp_path, monkeypatch, {"api_server_max_normalized_text_length": 1_048_576}, age_seconds=90_000)
    assert manifest_cap() == (1_048_576, "stale")
    write_manifest(tmp_path, monkeypatch, {"api_server_max_normalized_text_length": None})
    assert manifest_cap() == (None, "missing")
    write_manifest(tmp_path, monkeypatch, None)  # schema 1.0: no gateway section at all
    assert manifest_cap() == (None, "missing")
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(tmp_path / "absent.json"))
    assert manifest_cap() == (None, "absent")
    garbage = tmp_path / "garbage.json"
    garbage.write_text("{not json")
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(garbage))
    assert manifest_cap() == (None, "unreadable")
    garbage.write_text(json.dumps({"profiles": {}}))  # no verified_at
    assert manifest_cap() == (None, "unreadable")
    garbage.write_text(json.dumps([1, 2, 3]))  # not an object
    assert manifest_cap() == (None, "unreadable")


def test_a_gateway_section_that_is_not_an_object_is_no_value(tmp_path, monkeypatch) -> None:
    # (F5) A corrupted or hand-edited manifest never crashes the cap derivation; it is simply no attestation.
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", None)
    for gateway in ("1048576", ["api_server_max_normalized_text_length", 1_048_576], 1_048_576, True):
        write_manifest(tmp_path, monkeypatch, gateway)
        assert manifest_cap() == (None, "missing")
        assert message_cap() == (UPSTREAM_MESSAGE_CAP, "default")
    write_manifest(tmp_path, monkeypatch, {"api_server_max_normalized_text_length": "1048576"})  # a string
    assert message_cap() == (UPSTREAM_MESSAGE_CAP, "default")


def test_chat_json_refuses_an_oversized_message_before_posting(gateway, monkeypatch) -> None:
    serve, calls = gateway
    monkeypatch.setattr(hermes_client, "message_cap", lambda: (50, "override"))
    with pytest.raises(HermesMessageTooLarge):
        chat_json("art-director", "sys", "u" * 51, Reply, timeout=5, transport=serve([completion('{"answer": "x"}')]))
    assert calls == []


def test_empty_override_means_unset(monkeypatch) -> None:
    from app.core.config import Settings

    assert Settings(hermes_max_message_chars="").hermes_max_message_chars is None
    assert Settings(hermes_max_message_chars="2048").hermes_max_message_chars == 2048


@pytest.mark.parametrize("value", [-5, 0, "-5", "0"])
def test_override_must_be_a_positive_integer(value) -> None:
    # (F6) A zero or negative knob would refuse every message; it is a configuration error, not a cap.
    from pydantic import ValidationError

    from app.core.config import Settings

    with pytest.raises(ValidationError, match="hermes_max_message_chars"):
        Settings(hermes_max_message_chars=value)


def test_chat_json_retries_zero_is_a_single_attempt(gateway) -> None:
    serve, calls = gateway
    with pytest.raises(HermesError, match="invalid JSON once"):
        chat_json("p", "s", "u", Reply, timeout=5, retries=0, transport=serve([completion("nope")]))
    assert len(calls) == 1


def test_chat_json_default_retries_once_then_fails(gateway) -> None:
    serve, calls = gateway
    bad = completion("not json")
    with pytest.raises(HermesError, match="invalid JSON twice"):
        chat_json("p", "s", "u", Reply, timeout=5, transport=serve([bad, bad]))
    assert len(calls) == 2


@pytest.mark.parametrize("secret", [
    "API_SERVER_KEY=srv-secret-1", "password=hunter2", "passwd: hunter2", "HERMES_API_KEY: abc123xyz",
    "apikey=abc123xyz", "client_secret=abc123xyz", "access-token: abc123xyz",
    "Authorization: Basic dXNlcjpwYXNzd29yZA==", "Authorization: Bearer abc123xyz",
    '{"password": "hunter2"}', '{"API_SERVER_KEY": "srv-secret-1"}',
])
def test_redact_widened_shapes(secret) -> None:
    out = hermes_client.redact(secret)
    assert "[REDACTED]" in out
    for token in ("srv-secret-1", "hunter2", "abc123xyz", "dXNlcjpwYXNzd29yZA"):
        assert token not in out


def test_redact_quoted_secret_with_spaces_goes_through_the_closing_quote() -> None:
    out = hermes_client.redact('{"password": "correct horse battery staple", "model": "m"}')
    assert "horse" not in out and "staple" not in out and '"model": "m"' in out
    out = hermes_client.redact("secret='two words here' after")
    assert "words" not in out and "here" not in out and out.endswith(" after")
    assert "tail" not in hermes_client.redact('api_key="a \\"quoted\\" tail"')


@pytest.mark.parametrize("prose", [
    "the token is expired", "max_tokens: 4096", "token_count=17", "tokens: 5", "Basic authentication is off",
    "a monkey: here", "keyboard: us", "press the key: enter", "secretary: Pat",
])
def test_redact_leaves_ordinary_prose_alone(prose) -> None:
    assert hermes_client.redact(prose) == prose


@pytest.mark.parametrize("text, leaked", [
    ('token="abc', "abc"), ('password="hunter2', "hunter2"), ('{"api_key": "sk-trunc', "sk-trunc"),
    ("secret='sec-trunc", "sec-trunc"),
])
def test_redact_unterminated_quoted_value(text, leaked) -> None:
    out = hermes_client.redact(text)
    assert leaked not in out and "[REDACTED]" in out


def test_redact_keeps_the_quotes_of_json_values() -> None:
    out = hermes_client.redact('{"token": "tok-1", "password": "a b c", "n": "x"}')
    assert out == '{"token": "[REDACTED]", "password": "[REDACTED]", "n": "x"}'
    assert hermes_client.redact("secret='two words' z") == "secret='[REDACTED]' z"


@pytest.mark.parametrize("secret", [
    "OPENAI_API_KEY=k-1", "HERMES_API_KEY: k-1", "API_SERVER_KEY=k-1", "SERVER_KEY=k-1", "access_key=k-1",
    "AWS_SECRET_KEY=k-1", "private-key: k-1", "AUTH_KEY=k-1", "CLIENT_KEY=k-1", "api-key=k-1", "apikey=k-1",
    "access-token: k-1", "client_secret=k-1", "x_token=k-1", "passwd=k-1",
])
def test_redact_credential_names(secret) -> None:
    out = hermes_client.redact(secret)
    assert "k-1" not in out and "[REDACTED]" in out


@pytest.mark.parametrize("prose", [
    "section_key: intro", "template_key=gov", "storage_key: s3/abc", "agent_key=writer", "question_key: q1",
    "stable_key=x", "max_tokens: 4096", "token_count=17", "tokens: 5", "the token is expired", "secretary: Pat",
    "keyboard: us",
])
def test_redact_leaves_ordinary_identifiers_alone(prose) -> None:
    assert hermes_client.redact(prose) == prose


def test_redact_is_linear_on_long_runs() -> None:
    for text in ("a" * 32000, "see " + "Ab3_-" * 3200 + " end", "x" + "a-" * 8000 + "token"):
        started = time.monotonic()
        hermes_client.redact(text)
        assert time.monotonic() - started < 0.5


@pytest.mark.parametrize("secret", [
    "accessToken=k-1", "clientSecret: k-1", "apiKey=k-1", "mytoken=k-1", "userPassword=k-1", "STRIPE_KEY=k-1",
    "SIGNING_KEY: k-1", 'config {"accessToken": "k-1"}',
])
def test_redact_camel_case_and_suffix_names(secret) -> None:
    out = hermes_client.redact(secret)
    assert "k-1" not in out and "[REDACTED]" in out


@pytest.mark.parametrize("name", sorted(hermes_client.BENIGN_KEY_NAMES) + ["SECTION_KEY", "Cache_Key"])
def test_redact_leaves_benign_key_names(name) -> None:
    text = f"{name}=value-1"
    assert hermes_client.redact(text) == text


# --- one gateway session per call, and a per-call reasoning effort (Phase A) -------


def test_every_call_gets_a_fresh_session_id_and_the_json_retry_reuses_it(gateway) -> None:
    serve, calls = gateway
    transport = serve([completion("not json"), completion('{"answer": "ok"}')])
    chat_json("writer", "sys", "user", Reply, timeout=5, transport=transport)
    chat_json("writer", "sys", "user", Reply, timeout=5, transport=serve([completion('{"answer": "ok"}')]))
    assert len(calls) == 3
    ids = [c.headers["X-Hermes-Session-Id"] for c in calls]
    # the correction continues the first call's conversation; an identical prompt sent again must not rejoin it
    assert ids[0] == ids[1] and ids[2] != ids[0] and all(len(i) == 32 for i in ids)


def test_chat_text_gets_a_fresh_session_id_per_call(gateway) -> None:
    serve, calls = gateway
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "the same prompt"}]
    chat_text("writer", messages, timeout=5, transport=serve([completion("one")]))
    chat_text("writer", messages, timeout=5, transport=serve([completion("two")]))
    first, second = (c.headers["X-Hermes-Session-Id"] for c in calls)
    assert first != second and len(first) == len(second) == 32


def test_reasoning_effort_is_sent_as_model_options_only_when_set(gateway) -> None:
    serve, calls = gateway
    chat_json("writer", "s", "u", Reply, timeout=5, transport=serve([completion('{"answer": "x"}')]))
    chat_json("writer", "s", "u", Reply, timeout=5, reasoning_effort="high",
              transport=serve([completion('{"answer": "x"}')]))
    plain, asked = (json.loads(c.content) for c in calls)
    assert "model_options" not in plain  # the profile's configured effort applies
    assert asked["model_options"] == {"reasoning": {"enabled": True, "effort": "high"}}


def test_chat_text_passes_the_effort_and_an_empty_one_is_no_override(gateway) -> None:
    serve, calls = gateway
    chat_text("writer", [{"role": "user", "content": "u"}], timeout=5, reasoning_effort="low",
              transport=serve([completion("t")]))
    chat_text("writer", [{"role": "user", "content": "u"}], timeout=5, reasoning_effort="",
              transport=serve([completion("t")]))
    asked, blank = (json.loads(c.content) for c in calls)
    assert asked["model_options"] == {"reasoning": {"enabled": True, "effort": "low"}}
    assert "model_options" not in blank


def test_the_json_correction_re_post_carries_the_same_effort(gateway) -> None:
    serve, calls = gateway
    chat_json("writer", "s", "u", Reply, timeout=5, reasoning_effort="high",
              transport=serve([completion("not json"), completion('{"answer": "x"}')]))
    wanted = {"reasoning": {"enabled": True, "effort": "high"}}
    assert [json.loads(c.content)["model_options"] for c in calls] == [wanted, wanted]


def test_the_requested_effort_is_what_the_ledger_row_shows(gateway, tmp_path, monkeypatch) -> None:
    serve, _ = gateway
    path = tmp_path / "manifest.json"  # the profile's attested effort: "max"
    path.write_text(json.dumps({"verified_at": time.time(), "profiles": {"writer": {"reasoning_effort": "max"}}}))
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(path))
    chat_json("writer", "s", "u", Reply, timeout=5, reasoning_effort="high",
              transport=serve([completion('{"answer": "x"}')]))
    chat_text("writer", [{"role": "user", "content": "u"}], timeout=5, transport=serve([completion("t")]))
    with Session(db.engine) as session:  # the conftest's autouse in-memory engine takes the rows
        rows = session.exec(select(LlmCall).order_by(LlmCall.started_at)).all()
    assert [row.reasoning_effort for row in rows] == ["high", "max"]
