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
    HermesTransportInterrupted,
    chat_json,
    chat_text,
    chat_json_raw,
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


def test_single_surplus_brace_is_repaired_before_schema_and_business_checks(gateway):
    serve, calls = gateway
    seen = []
    result = chat_json("proposal-writer", "s", "u", Reply, timeout=5, retries=0,
                       repair=lambda data: data, check=lambda model: seen.append(model.answer),
                       transport=serve([completion('{"answer":"a } inside a string"} }')]))
    assert seen == [result.answer] == ["a } inside a string"]
    assert len(calls) == 1


@pytest.mark.parametrize("raw", ['{"answer":"ok"} {"answer":"other"}', '{"answer":"ok"}}}',
                                 '{"wrong":"value"} }', '{"answer":"ok", }', '{"answer":"ok" "extra":1}'])
def test_json_repair_does_not_accept_ambiguity_invalid_syntax_or_missing_fields(gateway, raw):
    serve, _ = gateway
    with pytest.raises(HermesError, match="invalid JSON"):
        chat_json("proposal-writer", "s", "u", Reply, timeout=5, retries=0,
                  repair=lambda data: data, transport=serve([completion(raw)]))


def test_no_surplus_brace_recovery_without_repair_option(gateway):
    serve, _ = gateway
    with pytest.raises(HermesError, match="invalid JSON"):
        chat_json("proposal-writer", "s", "u", Reply, timeout=5, retries=0,
                  transport=serve([completion('{"answer":"ok"} }')]))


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


# --- gateway failures by their own flags; a 429 as a concurrency limit (Phase A) ----------------------------------

USAGE = {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}
WRITER = [{"role": "user", "content": "hi"}]


def failed_turn(error: str | None = "Provider has been unresponsive") -> dict:
    """The gateway's answer (HTTP 200) to a run that failed: its failure copy as the message, finish_reason "error",
    and its own account of what went wrong under `hermes`."""
    return {**completion("Provider said: unresponsive", finish="error"), "usage": USAGE, "hermes": {
        "completed": False, "partial": False, "failed": True, "error": error, "error_code": "agent_error"}}


def truncated_turn(error: str | None = "Response truncated: the output limit was reached") -> dict:
    """A turn cut short by the output limit: some text, finish_reason "length", and `hermes.partial`. `completed` is
    left True and no header is sent, so only the length + partial pair says it is a failure."""
    return {**completion('{"answer": "cut of', finish="length"), "usage": USAGE, "hermes": {
        "completed": True, "partial": True, "failed": False, "error": error, "error_code": "output_truncated"}}


def incomplete_502() -> httpx.Response:
    """An empty failed run has nothing to return: the gateway answers 502 with an OpenAI-style error envelope."""
    return httpx.Response(502, headers={"X-Hermes-Completed": "false"}, json={"error": {
        "message": "Agent run did not produce a response.", "type": "server_error", "code": "agent_incomplete",
        "hermes": {"completed": False, "partial": False, "failed": True}}})


def limited(retry_after: str | None = "1") -> httpx.Response:
    """The gateway's concurrency reject: HTTP 429 with a Retry-After in whole seconds."""
    return httpx.Response(429, headers={} if retry_after is None else {"Retry-After": retry_after},
                          json={"error": {"message": "Too many concurrent runs", "code": "rate_limit_exceeded"}})


@pytest.fixture
def sleeps(monkeypatch) -> list:
    """The waits the client asked for; nothing sleeps."""
    waited: list = []
    monkeypatch.setattr(hermes_client.time, "sleep", lambda seconds: waited.append(seconds))
    return waited


def ledger_rows() -> list[LlmCall]:
    with Session(db.engine) as session:  # the conftest's autouse in-memory engine takes the rows
        return list(session.exec(select(LlmCall).order_by(LlmCall.started_at)).all())


def test_a_failed_turn_is_reported_with_the_gateways_message_and_never_json_retried(gateway) -> None:
    serve, calls = gateway
    with pytest.raises(HermesError, match="gave up on this call: Provider has been unresponsive") as e:
        chat_json("writer", "s", "u", Reply, timeout=5, transport=serve([failed_turn(), completion('{"answer": "x"}')]))
    assert e.value.outcome == "gateway_error" and len(calls) == 1


@pytest.mark.parametrize("reply, said", [
    (completion('{"answer": "x"}', finish="error"), "the run did not complete"),
    ({**completion('{"answer": "x"}'), "hermes": {"failed": True, "error": "provider down"}}, "provider down"),
    ({**completion('{"answer": "x"}'), "hermes": {"completed": False, "error": "run stalled"}}, "run stalled"),
    (httpx.Response(200, json=completion('{"answer": "x"}'), headers={"X-Hermes-Completed": "false"}),
     "the run did not complete"),
], ids=["finish_reason", "failed", "not-completed", "header"])
def test_each_of_the_gateways_flags_alone_marks_a_turn_failed(gateway, reply, said) -> None:
    # Each reply would validate as a Reply, and each carries exactly one flag: the flags decide, not the text.
    serve, calls = gateway
    with pytest.raises(HermesError, match=f"gave up on this call: {said}") as e:
        chat_json("writer", "s", "u", Reply, timeout=5, transport=serve([reply, completion('{"answer": "x"}')]))
    assert e.value.outcome == "gateway_error" and len(calls) == 1


def test_flags_that_say_the_turn_completed_are_not_a_failure(gateway) -> None:
    serve, _ = gateway
    reply = httpx.Response(200, headers={"X-Hermes-Completed": "true"}, json={
        **completion('{"answer": "ok"}'), "hermes": {"completed": True, "partial": False, "failed": False}})
    assert chat_json("writer", "s", "u", Reply, timeout=5, transport=serve([reply])).answer == "ok"


def test_an_incomplete_502_is_a_gateway_error(gateway) -> None:
    serve, calls = gateway
    with pytest.raises(HermesError, match="gave up on this call: Agent run did not produce a response") as e:
        chat_json("writer", "s", "u", Reply, timeout=5,
                  transport=serve([incomplete_502(), completion('{"answer": "x"}')]))
    assert e.value.outcome == "gateway_error" and len(calls) == 1


@pytest.mark.parametrize("reply", [
    httpx.Response(500, text="boom"),
    httpx.Response(502, text="<html>Bad Gateway</html>"),  # a proxy in front of the gateway
    httpx.Response(502, json={"error": {"message": "upstream down", "code": "bad_gateway"}}),
    httpx.Response(502, json=["not", "an", "object"]),
    httpx.Response(500, json={"error": {"message": "Internal Server Error"}}),  # LiteLLM's pass-through, cut
], ids=["500", "502-html", "502-other-code", "502-list", "500-litellm"])
def test_a_500_or_502_with_no_usage_is_a_transport_interruption(gateway, reply) -> None:
    """10-20 Test 1: a rolling restart of LiteLLM or the gateway cuts the call; LiteLLM answers 500 and a lost Hermes
    pod 502. Neither is a credential or profile problem."""
    serve, _ = gateway
    with pytest.raises(HermesTransportInterrupted) as e:
        chat_text("writer", WRITER, timeout=5, transport=serve([reply]))
    assert str(e.value) == f"The connection to Hermes was interrupted (HTTP {reply.status_code})."
    assert e.value.outcome == "transport_interrupted" == hermes_client.OUTCOME_TRANSPORT_INTERRUPTED
    assert isinstance(e.value, HermesError)


@pytest.mark.parametrize("status, said", [
    (401, "Hermes refused the gateway credential (HTTP 401)."),
    (403, "Hermes refused the gateway credential (HTTP 403)."),
    (404, "Hermes does not know the profile writer (HTTP 404)."),
    (418, "Hermes returned HTTP 418."),
    (503, "Hermes returned HTTP 503."),
])
def test_other_statuses_say_what_they_are(gateway, status, said) -> None:
    serve, _ = gateway
    with pytest.raises(HermesError) as e:
        chat_text("writer", WRITER, timeout=5, transport=serve([httpx.Response(status, text="no")]))
    assert str(e.value) == said and e.value.outcome == "http_error"
    assert not isinstance(e.value, HermesTransportInterrupted)


def test_a_500_that_reports_usage_is_not_an_interruption(gateway) -> None:
    serve, _ = gateway
    reply = httpx.Response(500, json={"error": {"message": "x"}, "usage": {"total_tokens": 7}})
    with pytest.raises(HermesError) as e:
        chat_text("writer", WRITER, timeout=5, transport=serve([reply]))
    assert not isinstance(e.value, HermesTransportInterrupted)
    assert str(e.value) == "Hermes returned HTTP 500." and e.value.outcome == "http_error"


def test_the_old_credential_sentence_is_gone() -> None:
    import inspect

    assert "check the profile and the gateway credential" not in inspect.getsource(hermes_client)


@pytest.mark.parametrize("error, said", [
    ("Response truncated: the output limit was reached", "Response truncated: the output limit was reached"),
    ("", "output truncated"),
    (None, "output truncated"),
])
def test_a_truncated_turn_is_a_gateway_error_not_a_json_problem(gateway, error, said) -> None:
    serve, calls = gateway
    with pytest.raises(HermesError, match=f"gave up on this call: {said}") as e:
        chat_json("writer", "s", "u", Reply, timeout=5,
                  transport=serve([truncated_turn(error), completion('{"answer": "x"}')]))
    assert e.value.outcome == "gateway_error" and len(calls) == 1  # not "invalid JSON", and no corrective re-post


def test_a_429_is_retried_after_the_retry_after_and_then_reported_as_a_concurrency_limit(gateway, sleeps) -> None:
    serve, calls = gateway
    result = chat_json("writer", "s", "u", Reply, timeout=5,
                       transport=serve([limited("2"), completion('{"answer": "x"}')]))
    assert result.answer == "x" and sleeps == [2] and len(calls) == 2
    first, again = calls
    assert again.content == first.content and again.headers["authorization"] == first.headers["authorization"]
    assert again.headers["X-Hermes-Session-Id"] == first.headers["X-Hermes-Session-Id"]  # the same gateway session
    assert len(ledger_rows()) == 1  # the waits are inside the one call

    sleeps.clear()
    earlier = len(calls)
    with pytest.raises(HermesError, match="The gateway is at its concurrency limit for writer") as e:
        chat_json("writer", "s", "u", Reply, timeout=5, transport=serve([limited("1") for _ in range(20)]))
    assert e.value.outcome == "rate_limited"
    assert sleeps == [1, 2, 4, 8, 16] and sum(sleeps) <= 60  # doubling; the next wait (32 s) would pass the 60 s budget
    posts = calls[earlier:]
    assert len(posts) == len(sleeps) + 1
    assert len({c.headers["X-Hermes-Session-Id"] for c in posts}) == 1 and len({c.content for c in posts}) == 1


@pytest.mark.parametrize("header, first_wait", [
    (None, 1), ("3", 3), ("0", 1), ("-4", 1), ("soon", 1), ("2.5", 1), ("Wed, 21 Oct 2026 07:28:00 GMT", 1),
])
def test_retry_after_is_whole_seconds_of_at_least_one(gateway, sleeps, header, first_wait) -> None:
    # Absent or unreadable is one second; a zero or negative one would make the doubling wait loop spin.
    serve, _ = gateway
    chat_json("writer", "s", "u", Reply, timeout=5, transport=serve([limited(header), completion('{"answer": "x"}')]))
    assert sleeps == [first_wait]


@pytest.mark.parametrize("header, waited, posts", [("61", [], 1), ("30", [30], 2)])
def test_a_wait_that_does_not_fit_the_sixty_second_budget_is_not_taken(gateway, sleeps, header, waited, posts) -> None:
    serve, calls = gateway
    with pytest.raises(HermesError, match="concurrency limit") as e:
        chat_json("writer", "s", "u", Reply, timeout=5, transport=serve([limited(header) for _ in range(5)]))
    assert e.value.outcome == "rate_limited" and sleeps == waited and len(calls) == posts


def test_a_failure_on_the_re_post_is_reported_as_what_it_is(gateway, sleeps) -> None:
    serve, calls = gateway
    with pytest.raises(HermesError) as e:
        chat_text("writer", WRITER, timeout=5, transport=serve([limited("1"), httpx.ReadTimeout("slow")]))
    assert e.value.outcome == "timeout" and sleeps == [1] and len(calls) == 2


@pytest.mark.parametrize("reply, outcome", [
    (httpx.ReadTimeout("slow"), "timeout"),
    (httpx.ConnectError("down"), "unreachable"),
    (httpx.Response(401, text="nope"), "http_error"),
    ({"unexpected": True}, "bad_shape"),
    (httpx.Response(200, text="not json"), "bad_shape"),
    (completion("x", finish="length"), "bad_shape"),  # a stop reason the gateway gave no flags for
    (completion("   "), "empty"),
    (failed_turn(), "gateway_error"),
    (incomplete_502(), "gateway_error"),
])
def test_every_failure_carries_its_outcome(gateway, reply, outcome) -> None:
    serve, _ = gateway
    with pytest.raises(HermesError) as e:
        chat_text("writer", WRITER, timeout=5, transport=serve([reply]))
    assert e.value.outcome == outcome


def test_the_outcome_vocabulary_and_what_a_later_attempt_may_retry() -> None:
    assert hermes_client.RETRYABLE_OUTCOMES == frozenset({"gateway_error", "rate_limited", "unreachable"})
    assert [hermes_client.OUTCOME_GATEWAY_ERROR, hermes_client.OUTCOME_RATE_LIMITED,
            hermes_client.OUTCOME_UNREACHABLE] == ["gateway_error", "rate_limited", "unreachable"]
    assert HermesError("plain").outcome == "error"  # an error raised outside _complete keeps working
    assert HermesError("typed", outcome="empty").outcome == "empty"
    with pytest.raises(HermesMessageTooLarge) as e:
        check_message_sizes([{"role": "user", "content": "x" * 101}], cap=100)
    assert e.value.outcome == "refused"


def test_a_refused_message_carries_the_refused_outcome_through_the_call(gateway, monkeypatch) -> None:
    serve, calls = gateway
    monkeypatch.setattr(hermes_client, "message_cap", lambda: (50, "override"))
    with pytest.raises(HermesMessageTooLarge) as e:
        chat_text("writer", [{"role": "user", "content": "u" * 51}], timeout=5, transport=serve([]))
    assert e.value.outcome == "refused" and calls == []


@pytest.mark.parametrize("status, data, headers, expected", [
    (200, completion("fine"), {}, None),
    (200, completion("cut", finish="length"), {}, None),  # a bare "length" carries none of the gateway's flags
    (200, {**completion("fine"), "hermes": {"completed": True, "partial": False, "failed": False}},
     {"X-Hermes-Completed": "true"}, None),
    (200, {"unexpected": True}, {}, None),
    (200, ["not", "an", "object"], {}, None),
    (200, completion("x"), {"x-hermes-completed": "FALSE"}, "the run did not complete"),  # a header, in any case
    (200, completion("x"), httpx.Headers({"X-Hermes-Completed": "false"}), "the run did not complete"),
    (200, failed_turn(), {}, "Provider has been unresponsive"),
    (200, failed_turn("  "), {}, "the run did not complete"),
    (200, truncated_turn(None), {}, "output truncated"),
    (502, {"error": {"message": "Agent run did not produce a response.", "code": "agent_incomplete"}}, {},
     "Agent run did not produce a response."),
    (502, {"error": {"message": "", "code": "agent_incomplete"}}, {}, "the run did not produce a response"),
    (502, {"error": {"message": "upstream down", "code": "bad_gateway"}}, {}, None),
    (502, {"error": "agent_incomplete"}, {}, None),
    (500, {"error": {"message": "m", "code": "agent_incomplete"}}, {}, None),  # the gateway sends that code with 502
    (500, failed_turn(), {"X-Hermes-Completed": "false"}, None),  # the 200 shapes mean something only in a 200
    (429, {"error": {"message": "Too many concurrent runs"}}, {"Retry-After": "1"}, None),
])
def test_gateway_failure_reads_only_the_gateways_own_flags(status, data, headers, expected) -> None:
    assert hermes_client.gateway_failure(status, data, headers) == expected


def test_the_gateways_words_are_redacted_and_shortened_before_they_reach_an_error(gateway) -> None:
    serve, _ = gateway
    said = "Error code: 401 - Bearer secret-key rejected; api_key=sk-live-1\nretry later " + "x" * 2000
    with pytest.raises(HermesError) as e:
        chat_text("writer", WRITER, timeout=5, transport=serve([failed_turn(said)]))
    text = str(e.value)
    assert text.startswith("The gateway gave up on this call: Error code: 401 - Bearer [REDACTED]")
    assert "secret-key" not in text and "sk-live-1" not in text and "\n" not in text and len(text) < 600
    (row,) = ledger_rows()
    assert "secret-key" not in row.error and "sk-live-1" not in row.error


def test_the_ledger_rows_carry_the_new_outcomes(gateway, sleeps) -> None:
    serve, _ = gateway
    attempts = [
        [failed_turn()],
        [incomplete_502()],
        [truncated_turn()],
        [limited("1") for _ in range(20)],
        [limited("1"), completion("fine")],
        [httpx.ConnectError("down")],
        [httpx.Response(500, text="boom")],
        [{"unexpected": True}],
        [completion("   ")],
    ]
    for replies in attempts:
        try:
            chat_text("writer", WRITER, timeout=5, transport=serve(replies))
        except HermesError:
            pass
    rows = ledger_rows()
    assert [(row.outcome, row.http_status) for row in rows] == [
        ("gateway_error", 200), ("gateway_error", 502), ("gateway_error", 200), ("rate_limited", 429), ("ok", 200),
        ("unreachable", None), ("transport_interrupted", 500), ("bad_shape", 200), ("empty", 200)]  # a row per call
    said = [row.error for row in rows]
    assert "Provider has been unresponsive" in said[0] and "did not produce a response" in said[1]
    assert "output limit was reached" in said[2] and "concurrency limit for writer" in said[3] and said[4] is None
    assert rows[0].total_tokens == 12  # the tokens a failed turn spent are still recorded


def test_a_ledger_row_names_its_gateway_session_even_when_no_answer_arrived(gateway, sleeps) -> None:
    """The session id is minted before the POST, so the row of a call that timed out, could not connect, met the
    concurrency limit (the gateway's 429 echoes no session) or that the gateway gave up on still names the session to
    look for in the profile's state.db and logs. A session id the gateway answers with is the one recorded."""
    serve, calls = gateway
    gave_up = httpx.Response(502, headers={"X-Hermes-Session-Id": "gateway-session-7"}, json=incomplete_502().json())
    for replies in ([httpx.ReadTimeout("slow")], [httpx.ConnectError("down")], [limited("1") for _ in range(20)],
                    [incomplete_502()], [gave_up]):
        with pytest.raises(HermesError):
            chat_text("writer", WRITER, timeout=5, transport=serve(replies))
    sent = list(dict.fromkeys(c.headers["X-Hermes-Session-Id"] for c in calls))  # one id per call; a 429 re-post keeps it
    rows = ledger_rows()
    assert [row.outcome for row in rows] == ["timeout", "unreachable", "rate_limited", "gateway_error", "gateway_error"]
    assert len(sent) == 5 and all(len(session) == 32 for session in sent)
    assert [row.session_id for row in rows] == sent[:4] + ["gateway-session-7"]


def test_chat_json_raw_returns_the_object_unvalidated(gateway) -> None:
    serve, calls = gateway
    reply = completion('Here: {"draft_hash": "h", "candidates": [{"section": "Pricing"}], "extra": 1}')
    assert chat_json_raw("layout-editor", "sys", "usr", timeout=5, reasoning_effort="high", transport=serve([reply])) == {
        "draft_hash": "h", "candidates": [{"section": "Pricing"}], "extra": 1}
    (request,) = calls
    assert str(request.url) == "http://hermes.test:8642/p/layout-editor/v1/chat/completions"
    body = json.loads(request.content)
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["model_options"] == {"reasoning": {"enabled": True, "effort": "high"}}


@pytest.mark.parametrize("content", ["no json here", "[1, 2]", '{"a": [1, }'])
def test_chat_json_raw_refuses_a_reply_that_is_not_one_object(gateway, content) -> None:
    serve, calls = gateway
    with pytest.raises(HermesError, match="returned no JSON object"):
        chat_json_raw("layout-editor", "s", "u", timeout=5, transport=serve([completion(content)]))
    assert len(calls) == 1   # never re-sent: the editor makes one attempt


def test_chat_json_sends_content_parts(gateway) -> None:
    serve, calls = gateway
    parts = [{"type": "text", "text": "t"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}}]
    result = chat_json("cover-judge", "sys", parts, Reply, timeout=5, transport=serve([completion('{"answer": "x"}')]))
    assert result == Reply(answer="x")
    body = json.loads(calls[0].content)
    assert body["messages"][1] == {"role": "user", "content": parts}
    assert message_text_length(parts) == 1
    check_message_sizes([{"role": "user", "content": parts}], cap=1)  # only the text part counts
