"""Hermes calls in runtime-gateway mode (staging plan 4): every call goes to the bound proposal owner's runtime with a
short token; the static HERMES_API_BASE path is unchanged without RUNTIME_GATEWAY_URL."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest

from app.core.config import get_settings
from app.models import Client, Proposal
from app.schemas.adversarial import PanelConfig
from app.services import hermes_client, runtime_resolver
from app.services.adversarial import transport as t
from app.services.hermes_client import HermesError, chat_text
from tests.runtime_fixtures import GATEWAY, gateway, runtime_url, signing  # noqa: F401  (fixtures)
from tests.settings_fixtures import ACME

OWNER = uuid4()
MSGS = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]


def completion(content="ok") -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}


@pytest.fixture
def running(monkeypatch):
    """Every runtime is running at its gateway URL; counts the state queries."""
    seen = []

    def state(organization_id, membership_id):
        seen.append(membership_id)
        return "running", runtime_url(membership_id)

    monkeypatch.setattr(runtime_resolver, "runtime_state", state)
    # No manifest served unless a test says otherwise: nothing here reaches the network.
    monkeypatch.setattr(hermes_client.httpx, "get", lambda url, headers, timeout: httpx.Response(404))
    hermes_client.forget_manifests()
    yield seen
    hermes_client.forget_manifests()


@pytest.fixture
def shared_proposal(db_session) -> Proposal:
    client = Client(company_name="Co", organization_id=ACME)
    db_session.add(client)
    db_session.commit()
    proposal = Proposal(client_id=client.id, title="Shared", organization_id=ACME, owner_membership_id=OWNER)
    db_session.add(proposal)
    db_session.commit()
    return proposal


def recorder(replies):
    calls: list[httpx.Request] = []
    queue = list(replies)

    def handler(request):
        calls.append(request)
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    return httpx.MockTransport(handler), calls


def _claims(request, public):
    return jwt.decode(request.headers["Authorization"].removeprefix("Bearer "), public, algorithms=["EdDSA"],
                      audience="northstar-runtime")


@pytest.mark.parametrize("route_marker", [False, True])
def test_chat_text_posts_to_the_owner_runtime_with_a_jwt(gateway, running, shared_proposal, monkeypatch, route_marker):
    monkeypatch.setattr(get_settings(), "proposer_runtime_transport", "litellm" if route_marker else "direct")
    mock, calls = recorder([completion()])
    with runtime_resolver.bind_proposal(shared_proposal.id):
        assert chat_text("proposal-writer", MSGS, timeout=5, transport=mock) == "ok"
    assert str(calls[0].url) == f"{GATEWAY}/r/{OWNER}/p/proposal-writer/v1/chat/completions"
    assert _claims(calls[0], gateway.public)["sub"] == str(OWNER)
    assert calls[0].headers.get("X-Northstar-Transport") == ("proposer-v1" if route_marker else None)


def test_writer_role_prepares_and_runs_on_the_owner_transport(gateway, running, shared_proposal, db_session, monkeypatch):
    from app.schemas.proposal_writer import ProposalWriterRequest
    from app.services import llm_tasks, proposal_writer_service

    monkeypatch.setattr(get_settings(), "proposer_runtime_transport", "litellm")
    mock, calls = recorder([{"data": [{"id": "alias"}]}, {"data": []}, completion("draft")])
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(**{**kwargs, "transport": mock}))
    with runtime_resolver.bind_proposal(shared_proposal.id):
        profile = proposal_writer_service._prepared_profile(ProposalWriterRequest(), "writer", session=db_session)
        task = llm_tasks.TaskSpec("draft", llm_tasks.Persona("writer", "draft", "editor"), "Write.", "Text.")
        assert llm_tasks.run_sequence(profile, [task], timeout=5) == {"draft": "draft"}

    base = f"{GATEWAY}/r/{OWNER}/p/{profile}/v1/"
    assert [str(call.url) for call in calls] == [base + suffix for suffix in ("models", "toolsets", "chat/completions")]
    assert all(call.headers["X-Northstar-Transport"] == "proposer-v1" for call in calls)
    assert all(_claims(call, gateway.public)["sub"] == str(OWNER) for call in calls)


def test_static_mode_is_unchanged(monkeypatch):
    monkeypatch.setattr(get_settings(), "proposer_runtime_transport", "litellm")
    monkeypatch.setattr(get_settings(), "hermes_api_base", "http://hermes.test:8642")
    monkeypatch.setattr(hermes_client, "get_hermes_api_key", lambda: "secret-key")
    mock, calls = recorder([completion()])
    chat_text("proposal-writer", MSGS, timeout=5, transport=mock)
    assert str(calls[0].url) == "http://hermes.test:8642/p/proposal-writer/v1/chat/completions"
    assert calls[0].headers["Authorization"] == "Bearer secret-key"
    assert "X-Northstar-Transport" not in calls[0].headers


def test_unbound_call_in_gateway_mode_is_refused(gateway, running):
    mock, calls = recorder([completion()])
    with pytest.raises(HermesError) as refused:
        chat_text("proposal-writer", MSGS, timeout=5, transport=mock)
    assert refused.value.outcome == "refused" and calls == []


def test_runtime_not_running_503_clears_cache_and_names_state(gateway, running, shared_proposal, monkeypatch):
    cleared = []
    real = runtime_resolver.mark_not_running
    monkeypatch.setattr(runtime_resolver, "mark_not_running", lambda member: (cleared.append(member), real(member)))
    mock, _ = recorder([httpx.Response(503, json={"error": "runtime_not_running", "state": "starting"})])
    with runtime_resolver.bind_proposal(shared_proposal.id):
        with pytest.raises(HermesError) as stopped:
            chat_text("proposal-writer", MSGS, timeout=5, transport=mock)
    assert "starting" in str(stopped.value) and stopped.value.outcome == "unreachable"
    assert cleared == [OWNER]


def test_review_transport_carries_binding_into_pool_threads(gateway, running, shared_proposal, monkeypatch):
    monkeypatch.setattr(get_settings(), "proposer_runtime_transport", "litellm")
    with runtime_resolver.bind_proposal(shared_proposal.id):
        transport = t.HermesTransport(PanelConfig())
    seen = []

    class Response:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, _n):
            return b'{"data": []}'

    def urlopen(request, timeout):
        seen.append((request, timeout))
        return Response()

    monkeypatch.setattr(t.urllib.request, "urlopen", urlopen)
    config = transport.config
    profile = config.reviewers[0].profile

    def review_requests():
        base = transport._base(profile)
        transport._request(base + "/models")
        transport._request(base + "/chat/completions", {"messages": []}, {"Idempotency-Key": "attempt-1"})
        transport._request(base.removesuffix("/v1") + "/api/sessions/session-1")

    with ThreadPoolExecutor(1) as pool:  # the pool thread has no binding of its own
        pool.submit(review_requests).result()

    base = f"{GATEWAY}/r/{OWNER}/p/{profile}"
    cold_timeout = min(195, config.job_timeout_seconds)
    assert [(req.get_method(), req.full_url, timeout) for req, timeout in seen] == [
        ("GET", base + "/v1/models", cold_timeout),
        ("POST", base + "/v1/chat/completions", config.job_timeout_seconds),
        ("GET", base + "/api/sessions/session-1", cold_timeout),
    ]
    assert seen[1][0].get_header("Idempotency-key") == "attempt-1"
    for req, _ in seen:
        assert req.get_header("X-northstar-transport") == "proposer-v1"
        claims = jwt.decode(req.get_header("Authorization").removeprefix("Bearer "), gateway.public,
                            algorithms=["EdDSA"], audience="northstar-runtime")
        assert claims["sub"] == str(OWNER)


def _manifest_response(record_model="ns-review-a", tools=False):
    cfg = PanelConfig()
    reviewer = cfg.reviewers[0]
    return reviewer, {"verified_at": time.time(), "profiles": {reviewer.profile: dict(
        model=record_model, context_tokens=cfg.context_window_tokens, tools_enabled=tools, memory_enabled=False,
        fallback_enabled=False, config_sha256="c", persona_sha256="p")}}


def test_manifest_comes_from_the_runtime(gateway, running, shared_proposal, monkeypatch):
    monkeypatch.setattr(get_settings(), "proposer_runtime_transport", "litellm")
    asked = []

    def get(url, headers, timeout):
        assert headers["X-Northstar-Transport"] == "proposer-v1"
        assert timeout.read == 195 and timeout.connect == 10
        asked.append((url, headers["Authorization"]))
        return httpx.Response(404)

    monkeypatch.setattr(hermes_client.httpx, "get", get)
    with runtime_resolver.bind_proposal(shared_proposal.id):
        assert hermes_client.manifest_cap()[1] == "absent"
    assert asked[0][0] == f"{GATEWAY}/r/{OWNER}/.northstar/review-manifest"
    assert jwt.decode(asked[0][1].removeprefix("Bearer "), gateway.public, algorithms=["EdDSA"],
                      audience="northstar-runtime")["sub"] == str(OWNER)
    assert hermes_client.manifest_cap()[1] == "unreadable"  # unbound: counted unreadable, never raised


def _preflight(monkeypatch, manifest, binding=None):
    transport = t.HermesTransport(PanelConfig())
    transport.binding = binding
    monkeypatch.setattr(transport, "_manifest", lambda: json.dumps(manifest))

    def call(url, body=None, headers=None):
        if url.endswith("/models"):
            return {"data": [{"id": get_settings().hermes_model_alias}]}, {}
        return {"data": []}, {}

    monkeypatch.setattr(transport, "_request", call)
    monkeypatch.setattr(transport, "_base", lambda profile: "http://x/v1")
    return transport


def test_litellm_preflight_takes_the_model_from_the_manifest(gateway, monkeypatch):
    reviewer, manifest = _manifest_response("ns-review-a")
    assert reviewer.expected_model != "ns-review-a"
    attestation = _preflight(monkeypatch, manifest).preflight(reviewer)
    assert attestation["configured_model"] == "ns-review-a"


@pytest.mark.parametrize("model, tools", [("", False), ("ns-review-a", True)])
def test_litellm_preflight_still_refuses_empty_model_and_tools_on(gateway, monkeypatch, model, tools):
    reviewer, manifest = _manifest_response(model, tools)
    with pytest.raises(t.TransportError):
        _preflight(monkeypatch, manifest).preflight(reviewer)


def test_ollama_cloud_preflight_still_compares_models(monkeypatch):
    reviewer, manifest = _manifest_response("ns-review-a")
    with pytest.raises(t.TransportError, match="attestation"):
        _preflight(monkeypatch, manifest).preflight(reviewer)


def test_writer_config_uses_the_runtime_route(gateway, running, shared_proposal, monkeypatch, db_session):
    from app.services import proposal_writer_service as writer

    monkeypatch.setattr(writer.llm_roles, "profile_for", lambda *a, **k: "proposal-writer")
    monkeypatch.setattr(writer.app_config, "writer_profiles", lambda: {"proposal-writer"})
    monkeypatch.setattr(writer.hermes_client, "require_attested", lambda *a: None)
    with runtime_resolver.bind_proposal(shared_proposal.id):
        config = writer._resolve_llm_config(SimpleNamespace(), session=db_session)
    assert config["base_url"] == f"{GATEWAY}/r/{OWNER}/p/proposal-writer/v1"


def test_a_429_retry_takes_a_fresh_runtime_token(gateway, running, shared_proposal, monkeypatch):
    monkeypatch.setattr(hermes_client.time, "sleep", lambda seconds: None)
    tokens = iter(["first", "second"])
    monkeypatch.setattr(hermes_client, "hermes_route", lambda: (f"{GATEWAY}/r/{OWNER}", next(tokens)))
    mock, calls = recorder([httpx.Response(429, headers={"Retry-After": "1"}), completion()])
    with runtime_resolver.bind_proposal(shared_proposal.id):
        chat_text("proposal-writer", MSGS, timeout=5, transport=mock)
    assert [c.headers["Authorization"] for c in calls] == ["Bearer first", "Bearer second"]


def test_profile_preflight_refreshes_token_after_a_cold_start(monkeypatch):
    tokens = iter(["before-wake", "after-wake"])
    monkeypatch.setattr(hermes_client, "hermes_route", lambda: ("http://member.test", next(tokens)))
    monkeypatch.setattr(runtime_resolver, "gateway_enabled", lambda: True)
    transport, calls = recorder([{"data": [{"id": "alias"}]}, {"data": []}])
    assert hermes_client.preflight("ceo", transport=transport) == "alias"
    assert [r.headers["authorization"] for r in calls] == ["Bearer before-wake", "Bearer after-wake"]
    assert all(r.extensions["timeout"]["read"] == 195 for r in calls)


def test_passive_status_calls_gateway_health_without_waking_a_member(gateway, running, db_session, monkeypatch):
    from app.services import llm_status

    asked = []
    def no_http(*args, **kw):
        pytest.fail("passive status attempted to fetch a member manifest")
    monkeypatch.setattr(hermes_client.httpx, "get", no_http)
    monkeypatch.setattr(llm_status, "_gateway_health", lambda url: asked.append(url) or 200)
    llm_status.cache_clear()
    with runtime_resolver.bind_membership(ACME, OWNER):
        body = llm_status.status(db_session)
    assert asked == [GATEWAY]
    assert body["gateway"]["ok"] and not body["manifest"]["present"]
    assert not body["profiles"]["writer"]["attested"]
    llm_status.cache_clear()


def test_explicit_bound_writer_health_reuses_one_missing_manifest(gateway, running, db_session, monkeypatch):
    from app.api.routes import llm

    manifests, probes = [], []
    def get(url, headers, timeout):
        manifests.append(url)
        return httpx.Response(404)
    def probe(url, key, timeout):
        probes.append((url, key, timeout))
        return 200, {"data": [{"id": "alias"}] if url.endswith("/models") else []}, None
    monkeypatch.setattr(hermes_client.httpx, "get", get)
    monkeypatch.setattr(llm, "_probe", probe)
    with runtime_resolver.bind_membership(ACME, OWNER), hermes_client.runtime_manifest_snapshot(passive=False):
        body = llm._hermes_health(db_session, "proposal-writer", deadline=time.monotonic() + 205)
    assert len(manifests) == 1 and len(probes) == 3
    assert all(url.startswith(runtime_url(OWNER)) and key and 0 < timeout <= 195 for url, key, timeout in probes)
    assert body["gateway_health"] == 200 and not body["attested"]


def test_only_bound_member_rpcs_select_passthrough_for_probe_and_preflight(gateway, running, monkeypatch):
    from app.api.routes import llm

    monkeypatch.setattr(get_settings(), "proposer_runtime_transport", "litellm")
    endpoint = runtime_url(OWNER) + "/p/writer/v1/models"
    assert hermes_client.transport_headers(endpoint) == {}
    captured = []

    def observe(request, timeout):
        captured.append((request, timeout))
        raise TimeoutError

    monkeypatch.setattr(llm.urllib.request, "urlopen", observe)
    with runtime_resolver.bind_membership(ACME, OWNER):
        assert hermes_client.transport_headers(GATEWAY + "/healthz") == {}
        assert hermes_client.transport_headers("https://static.test/r/" + str(OWNER) + "/health") == {}
        assert llm._probe(endpoint, "membership-token", timeout=195)[2] == "TimeoutError"
        mock, requests = recorder([{"data": [{"id": "alias"}]}, {"data": []}])
        assert hermes_client.preflight("writer", transport=mock) == "alias"
    assert len(captured) == 1
    request, timeout = captured[0]
    assert timeout == 195
    assert request.get_header("X-northstar-transport") == "proposer-v1"
    assert request.get_header("Authorization") == "Bearer membership-token"
    assert [r.url.path.rsplit("/", 1)[1] for r in requests] == ["models", "toolsets"]
    assert all(r.headers["X-Northstar-Transport"] == "proposer-v1" for r in requests)
    assert all(r.extensions["timeout"]["read"] == 195 for r in requests)
