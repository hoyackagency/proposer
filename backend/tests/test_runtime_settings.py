"""Staging settings (staging plan 04): LLM mode, runtime gateway, migration and storage flags. Defaults are the desktop."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings, get_settings

STAGING_VARIABLES = (
    "PROPOSER_RUNTIME_TRANSPORT", "PROPOSER_TRANSPORT_GATEWAY_ORIGIN", "RAILWAY_ENVIRONMENT_NAME", "NORTHSTAR_LLM_MODE", "PROPOSER_RUN_MIGRATIONS",
    "RUNTIME_GATEWAY_URL", "RUNTIME_SIGNING_KEY",
    "RUNTIME_SIGNING_KEY_FILE", "RUNTIME_SIGNING_KID", "RUNTIME_WAIT_SECONDS", "STORAGE_REQUIRED", "AUTH_REQUIRED",
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in STAGING_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_defaults_keep_desktop_behaviour():
    s = Settings()
    assert (s.northstar_llm_mode, s.proposer_run_migrations, s.runtime_gateway_url, s.storage_required) == \
        ("ollama-cloud", True, None, False)
    assert s.runtime_wait_seconds == 180


def test_run_migrations_zero_is_false(monkeypatch):
    monkeypatch.setenv("PROPOSER_RUN_MIGRATIONS", "0")
    assert Settings().proposer_run_migrations is False


def test_gateway_needs_litellm_key_and_kid(monkeypatch):
    monkeypatch.setenv("RUNTIME_GATEWAY_URL", "https://hermes.test/")
    with pytest.raises(ValidationError, match="NORTHSTAR_LLM_MODE=litellm"):
        Settings()
    monkeypatch.setenv("NORTHSTAR_LLM_MODE", "litellm")
    with pytest.raises(ValidationError, match="RUNTIME_SIGNING_KEY"):
        Settings()
    monkeypatch.setenv("RUNTIME_SIGNING_KEY", "pem")
    with pytest.raises(ValidationError, match="RUNTIME_SIGNING_KID"):
        Settings()
    monkeypatch.setenv("RUNTIME_SIGNING_KID", "k1")
    with pytest.raises(ValidationError, match="AUTH_REQUIRED"):
        Settings()
    monkeypatch.setenv("AUTH_REQUIRED", "true")
    assert Settings().runtime_gateway_url == "https://hermes.test"


def test_blank_gateway_is_unset(monkeypatch):
    monkeypatch.setenv("RUNTIME_GATEWAY_URL", "  ")
    monkeypatch.setenv("NORTHSTAR_LLM_MODE", "")
    s = Settings()
    assert (s.runtime_gateway_url, s.northstar_llm_mode) == (None, "ollama-cloud")


def test_litellm_without_gateway_is_allowed(monkeypatch):
    monkeypatch.setenv("NORTHSTAR_LLM_MODE", "litellm")
    assert Settings().northstar_llm_mode == "litellm"


def test_unknown_llm_mode_is_refused(monkeypatch):
    monkeypatch.setenv("NORTHSTAR_LLM_MODE", "openai")
    with pytest.raises(ValidationError):
        Settings()


def test_wait_seconds_bounds(monkeypatch):
    monkeypatch.setenv("RUNTIME_WAIT_SECONDS", "0")
    with pytest.raises(ValidationError):
        Settings()
    monkeypatch.setenv("RUNTIME_WAIT_SECONDS", "1801")
    with pytest.raises(ValidationError):
        Settings()


def test_signing_key_file_is_read(monkeypatch, tmp_path):
    (tmp_path / "k").write_text("PEM\n")
    monkeypatch.setenv("RUNTIME_SIGNING_KEY_FILE", str(tmp_path / "k"))
    assert get_settings().runtime_signing_key == "PEM"


@pytest.mark.parametrize(("environment", "origin", "approved", "enabled"), [
    ("staging", "https://hermes.northstar.staging.hoyack.ai", None, True),
    ("staging", "https://hermes.northstar.staging.hoyack.ai", "https://agents.example.org", False),
    ("staging", "https://agents.example.org", "https://agents.example.org", False),
    ("production", "https://agents.example.org", "https://agents.example.org", True),
    ("production", "https://agents.example.org", None, False),
    ("production", "https://other.example.org", "https://agents.example.org", False),
    ("production", "https://hermes.northstar.staging.hoyack.ai", "https://hermes.northstar.staging.hoyack.ai", False),
    ("production", "http://agents.example.org", "http://agents.example.org", False),
    ("production", "https://agents.example.org/path", "https://agents.example.org/path", False),
    ("preview", "https://agents.example.org", "https://agents.example.org", False),
    ("staging", "https://litellm-staging.nstarbid.com", "https://litellm-staging.nstarbid.com", True),
    ("staging", "https://litellm-staging.nstarbid.com", None, False),
    ("staging", "https://hermes.northstar.staging.hoyack.ai", "https://hermes.northstar.staging.hoyack.ai", True),
    ("staging", "https://litellm-staging.nstarbid.com", "https://hermes.northstar.staging.hoyack.ai", False),
    ("staging", "https://litellm.nstarbid.com", "https://litellm.nstarbid.com", False),
    ("production", "https://litellm-staging.nstarbid.com", "https://litellm-staging.nstarbid.com", False),
    ("production", "https://litellm.nstarbid.com", "https://litellm.nstarbid.com", True),
])
def test_proposer_transport_requires_a_matching_environment_origin(monkeypatch, environment, origin, approved, enabled):
    for name, value in {
        "RAILWAY_ENVIRONMENT_NAME": environment, "NORTHSTAR_LLM_MODE": "litellm", "RUNTIME_GATEWAY_URL": origin,
        "RUNTIME_SIGNING_KEY": "pem", "RUNTIME_SIGNING_KID": "k1", "AUTH_REQUIRED": "true",
    }.items():
        monkeypatch.setenv(name, value)
    if approved is not None:
        monkeypatch.setenv("PROPOSER_TRANSPORT_GATEWAY_ORIGIN", approved)
    assert Settings().proposer_runtime_transport == "direct"
    monkeypatch.setenv("PROPOSER_RUNTIME_TRANSPORT", "litellm")
    if enabled:
        assert Settings().proposer_runtime_transport == "litellm"
    else:
        with pytest.raises(ValidationError, match="approved HTTPS gateway origin"):
            Settings()
