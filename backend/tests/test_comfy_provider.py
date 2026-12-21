"""COMFY_PROVIDER / COMFY_BASE_URL select the ComfyUI provider per environment (Phase 10.1, D-07; D-08 deferred).

Infisical /apps/proposer-api sets the two values per environment (staging and production: cloud; drill: local). Set,
they decide over the legacy implicit rule; unset, today's behaviour is unchanged. The cloud key only ever goes to the
cloud. Every value here is synthetic.
"""

import logging

import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.services import integration_status as status
from app.services.visuals import worker

CLOUD_KEY = "synthetic-comfy-cloud-key"
LOCAL_URL = "http://192.168.0.30:8188"
COMFY_ENV = (
    "COMFY_PROVIDER", "COMFY_BASE_URL", "COMFYUI_SERVER", "COMFYUI_API_KEY", "COMFY_CLOUD_API_KEY",
    "COMFY_CLOUD_API_KEY_FILE", "COMFYUI_API_KEY_FILE", "COMFY_CLOUD_BASE_URL",
    "COMFYUI_TEXT_ENCODER", "COMFYUI_VAE", "COMFYUI_MODEL",
    "RAILWAY_ENVIRONMENT_NAME", "RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID",
)


@pytest.fixture
def comfy_env(monkeypatch):
    for name in COMFY_ENV:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()

    def apply(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()
        return get_settings()

    yield apply
    get_settings.cache_clear()


def test_provider_cloud_selects_cloud_with_the_key(comfy_env):
    settings = comfy_env(COMFY_PROVIDER="cloud", COMFY_BASE_URL="https://cloud.comfy.org/",
                         COMFY_CLOUD_API_KEY=CLOUD_KEY)
    assert settings.comfyui_cloud is True
    assert settings.comfyui_url == "https://cloud.comfy.org"
    client = worker._comfy()
    assert client is not None and client._key == CLOUD_KEY
    assert str(client._api.base_url).rstrip("/") == "https://cloud.comfy.org"


def test_provider_cloud_ignores_a_legacy_local_server(comfy_env):
    # An explicit cloud choice never sends the key to a COMFYUI_SERVER left over from a local setup.
    settings = comfy_env(COMFY_PROVIDER="cloud", COMFYUI_SERVER=LOCAL_URL, COMFY_CLOUD_API_KEY=CLOUD_KEY)
    assert settings.comfyui_cloud is True
    assert settings.comfyui_url == "https://cloud.comfy.org"


def test_provider_cloud_without_a_key_has_no_client(comfy_env):
    comfy_env(COMFY_PROVIDER="cloud", COMFY_BASE_URL="https://cloud.comfy.org")
    assert worker._comfy() is None  # the worker then fails the candidate with NO_KEY
    assert "COMFY_CLOUD_API_KEY" in worker.NO_KEY


def test_provider_local_wins_over_a_present_cloud_key(comfy_env, monkeypatch, tmp_path):
    key_file = tmp_path / "comfy"
    key_file.write_text(CLOUD_KEY)
    monkeypatch.setenv("COMFY_CLOUD_API_KEY_FILE", str(key_file))
    settings = comfy_env(COMFY_PROVIDER="local", COMFY_BASE_URL=LOCAL_URL, COMFYUI_API_KEY=CLOUD_KEY,
                         COMFY_CLOUD_API_KEY=CLOUD_KEY)
    assert settings.comfyui_cloud is False
    assert settings.comfyui_url == LOCAL_URL
    client = worker._comfy()
    assert client is not None and client._key == ""  # the local graph, no key, no X-API-Key header
    assert "X-API-Key" not in client._api.headers
    assert str(client._api.base_url).rstrip("/") == LOCAL_URL


@pytest.mark.parametrize("env, cloud, url", [
    ({}, True, "https://cloud.comfy.org"),
    ({"COMFYUI_SERVER": "192.168.0.30:8188"}, False, LOCAL_URL),
    ({"COMFYUI_SERVER": LOCAL_URL, "COMFYUI_API_KEY": CLOUD_KEY}, True, LOCAL_URL),
    ({"COMFYUI_SERVER": "https://cloud.comfy.org/api"}, True, "https://cloud.comfy.org"),
])
def test_unset_provider_keeps_the_legacy_rules(comfy_env, env, cloud, url):
    settings = comfy_env(**env)
    assert settings.comfy_provider is None and settings.comfy_base_url is None
    assert settings.comfyui_cloud is cloud
    assert settings.comfyui_url == url


@pytest.mark.parametrize("env, variable", [
    ({"COMFY_PROVIDER": "secret-provider-value"}, "COMFY_PROVIDER"),
    ({"COMFY_PROVIDER": "local", "COMFY_BASE_URL": "ftp://secret-host-value:8188"}, "COMFY_BASE_URL"),
    ({"COMFY_BASE_URL": "secret-host-value"}, "COMFY_BASE_URL"),
    ({"COMFY_PROVIDER": "local"}, "COMFY_BASE_URL"),
])
def test_invalid_values_name_the_variable_not_the_value(comfy_env, monkeypatch, env, variable):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError) as raised:
        Settings()
    message = str(raised.value)
    assert variable in message
    assert "secret-provider-value" not in message and "secret-host-value" not in message


def test_blank_values_are_unset(comfy_env):
    settings = comfy_env(COMFY_PROVIDER=" ", COMFY_BASE_URL="")
    assert settings.comfy_provider is None and settings.comfy_base_url is None


@pytest.mark.parametrize("url", [LOCAL_URL, "http://comfy.local:8188", "http://comfyui:8188", "http://10.0.0.5:8188"])
def test_local_on_railway_warns_once_and_reports_no_route(comfy_env, caplog, url):
    comfy_env(COMFY_PROVIDER="local", COMFY_BASE_URL=url, RAILWAY_ENVIRONMENT_NAME="staging")
    with caplog.at_level(logging.WARNING):
        status.warn_comfy_route()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "comfy" in r.getMessage().lower()]
    assert len(warnings) == 1
    assert "/comfy/" in warnings[0].getMessage() and "COMFY_PROVIDER=cloud" in warnings[0].getMessage()
    assert status.comfy_provider_status() == {"provider": "local", "state": "no-route"}

    def no_network(request):  # pragma: no cover - the test must not reach the network
        raise AssertionError("no network call expected")

    assert status.run_test("comfy-cloud", transport=httpx.MockTransport(no_network)) == "no_route"


def test_cloud_on_railway_does_not_warn(comfy_env, caplog):
    comfy_env(COMFY_PROVIDER="cloud", COMFY_BASE_URL="https://cloud.comfy.org", RAILWAY_ENVIRONMENT_NAME="staging")
    with caplog.at_level(logging.WARNING):
        status.warn_comfy_route()
    assert not [r for r in caplog.records if "comfy" in r.getMessage().lower()]
    assert status.comfy_provider_status() == {"provider": "cloud", "state": "configured"}


def test_local_with_a_public_url_on_railway_is_not_flagged(comfy_env):
    comfy_env(COMFY_PROVIDER="local", COMFY_BASE_URL="https://litellm-staging.nstarbid.com/comfy",
              RAILWAY_ENVIRONMENT_NAME="staging")
    assert status.comfy_provider_status() == {"provider": "local", "state": "configured"}


def test_status_cloud_tests_api_user_with_the_key(comfy_env):
    comfy_env(COMFY_PROVIDER="cloud", COMFY_BASE_URL="https://cloud.comfy.org", COMFY_CLOUD_API_KEY=CLOUD_KEY)
    seen: list[httpx.Request] = []

    def answer(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "u"})

    assert status.run_test("comfy-cloud", transport=httpx.MockTransport(answer)) == "working"
    assert str(seen[0].url) == "https://cloud.comfy.org/api/user"
    assert seen[0].headers["X-API-Key"] == CLOUD_KEY


@pytest.mark.parametrize("answer, result", [
    (lambda request: httpx.Response(200, text="<html>"), "working"),
    (lambda request: httpx.Response(502), "unreachable"),
    (lambda request: (_ for _ in ()).throw(httpx.ConnectTimeout("timeout")), "unreachable"),
])
def test_status_local_off_railway_is_a_keyless_read(comfy_env, answer, result):
    comfy_env(COMFY_PROVIDER="local", COMFY_BASE_URL=LOCAL_URL, COMFY_CLOUD_API_KEY=CLOUD_KEY)
    seen: list[httpx.Request] = []

    def record(request):
        seen.append(request)
        return answer(request)

    assert status.run_test("comfy-cloud", transport=httpx.MockTransport(record)) == result
    assert str(seen[0].url) == LOCAL_URL + "/"
    assert "X-API-Key" not in seen[0].headers and "Authorization" not in seen[0].headers
    assert status.LOCAL_TEST_TIMEOUT_SECONDS == 3.0
    assert status.comfy_provider_status() == {"provider": "local", "state": "configured"}


def test_qwen_cloud_worker_forwards_custom_encoder_and_vae(comfy_env):
    comfy_env(COMFY_PROVIDER="cloud", COMFY_CLOUD_API_KEY=CLOUD_KEY,
              COMFYUI_TEXT_ENCODER="custom-encoder.safetensors", COMFYUI_VAE="custom-vae.safetensors")
    client = worker._comfy()
    assert client is not None
    try:
        assert client._text_encoder == "custom-encoder.safetensors"
        assert client._vae == "custom-vae.safetensors"
    finally:
        client.close()
