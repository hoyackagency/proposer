"""WS14: the writer client, the reviewer transport and GET /llm/hermes/health share one set of preflight predicates."""

import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import app.api.routes.llm as llm_routes
from app.core import config
from app.main import app as fastapi_app
from app.services import hermes_client
from app.services.adversarial import transport as transport_module
from app.services.adversarial.packet import canonical
from app.schemas.adversarial import PanelConfig
from app.services.adversarial.transport import HermesTransport, TransportError

GOOD_MODELS = {"data": [{"id": "a"}]}
NO_TOOLS = {"data": [{"name": "terminal", "enabled": False}]}

# name, models status, models body, toolsets body, accepted
CASES = [
    ("good", 200, GOOD_MODELS, NO_TOOLS, True),
    ("empty-models", 200, {"data": []}, NO_TOOLS, False),
    ("non-list-toolsets", 200, GOOD_MODELS, {"data": 5}, False),
    ("non-dict-toolset-entry", 200, GOOD_MODELS, {"data": [7]}, False),
    ("enabled-toolset", 200, GOOD_MODELS, {"data": [{"name": "web", "enabled": True}]}, False),
    ("models-403", 403, None, NO_TOOLS, False),
]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_API_BASE", "http://gateway.test:8643")
    monkeypatch.setenv("HERMES_API_KEY", "test-parity-key")
    monkeypatch.setenv("HERMES_API_KEY_FILE", str(tmp_path / "missing.env"))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    monkeypatch.delenv("HERMES_MODEL_ALIAS", raising=False)
    config.get_settings.cache_clear()
    yield monkeypatch
    config.get_settings.cache_clear()


def _client_verdict(status, models, tools) -> bool:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(status, json=models) if status == 200 else httpx.Response(status)
        return httpx.Response(200, json=tools)

    try:
        hermes_client.preflight("ceo", transport=httpx.MockTransport(handler))
    except hermes_client.HermesError:
        return False
    return True


def _transport_verdict(env, tmp_path, status, models, tools) -> bool:
    cfg = PanelConfig()
    reviewer = cfg.reviewers[0]
    manifest = tmp_path / "profiles.json"
    manifest.write_text(
        canonical(
            {
                "verified_at": time.time(),
                "profiles": {
                    reviewer.profile: dict(
                        model=reviewer.expected_model,
                        context_tokens=cfg.context_window_tokens,
                        tools_enabled=False,
                        memory_enabled=False,
                        fallback_enabled=False,
                        config_sha256="config-hash",
                        persona_sha256="persona-hash",
                    )
                },
            }
        )
    )
    env.setattr(
        transport_module,
        "get_settings",
        lambda: SimpleNamespace(
            hermes_api_base="http://gateway", hermes_model_alias="a", hermes_review_manifest_file=str(manifest)
        ),
    )
    env.setattr(transport_module, "get_hermes_api_key", lambda: "test-parity-key")
    transport = HermesTransport(cfg)

    def request(url, body=None, headers=None):
        if url.endswith("/models"):
            if status != 200:
                raise TransportError(f"Hermes reviewer route returned HTTP {status}.")
            return models, {}
        return tools, {}

    env.setattr(transport, "_request", request)
    try:
        transport.preflight(reviewer)
    except TransportError:
        return False
    return True


def _health_verdict(env, status, models, tools) -> bool:
    def probe(url, api_key, timeout=10.0):
        if url.endswith("/health"):
            return 200, {"status": "ok"}, None
        if url.endswith("/toolsets"):
            return 200, tools, None
        return status, (models if status == 200 else None), None

    env.setattr(llm_routes, "_probe", probe)
    return TestClient(fastapi_app).get("/api/v1/llm/hermes/health", params={"profile": "ceo"}).json()["ok"]


@pytest.mark.parametrize("name,status,models,tools,accepted", CASES, ids=[c[0] for c in CASES])
def test_all_three_preflights_agree(env, tmp_path, name, status, models, tools, accepted) -> None:
    assert _client_verdict(status, models, tools) is accepted
    assert _transport_verdict(env, tmp_path, status, models, tools) is accepted
    assert _health_verdict(env, status, models, tools) is accepted


def test_the_helpers_fail_closed() -> None:
    assert hermes_client.advertised_models(GOOD_MODELS) == ["a"]
    assert hermes_client.advertised_models({"data": [7, {"id": ""}, {"id": "b"}]}) == ["b"]
    assert hermes_client.advertised_models(None) == [] and hermes_client.advertised_models({"data": 5}) == []
    assert hermes_client.enabled_toolsets(NO_TOOLS) == []
    assert hermes_client.enabled_toolsets({"data": [{"name": "web", "enabled": True}]}) == ["web"]
    assert hermes_client.enabled_toolsets({"data": 5}) == ["<malformed>"]
    assert hermes_client.enabled_toolsets({"data": [7]}) == ["<malformed>"]
    assert hermes_client.enabled_toolsets("nope") == ["<malformed>"]


def test_health_errors_on_models_403(env) -> None:
    env.setattr(llm_routes, "_probe", _probe_with(models=(403, None, None)))
    body = TestClient(fastapi_app).get("/api/v1/llm/hermes/health", params={"profile": "ceo"}).json()
    assert body["ok"] is False and body["errors"]
    assert any("403" in e for e in body["errors"])


def test_health_errors_on_connection_error(env) -> None:
    env.setattr(llm_routes, "_probe", _probe_with(models=(None, None, "ConnectError")))
    body = TestClient(fastapi_app).get("/api/v1/llm/hermes/health", params={"profile": "ceo"}).json()
    assert body["ok"] is False and body["errors"]
    assert any("ConnectError" in e for e in body["errors"])


def _probe_with(models):
    def probe(url, api_key, timeout=10.0):
        if url.endswith("/health"):
            return 200, {"status": "ok"}, None
        if url.endswith("/toolsets"):
            return 200, NO_TOOLS, None
        return models

    return probe
