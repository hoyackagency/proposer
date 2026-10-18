"""Test-session setup shared by every test module."""

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine

from app.core.config import get_settings


@pytest.fixture(autouse=True)
def isolated_global_engine(monkeypatch):
    """app.core.db.engine is a fresh in-memory database with the schema init_db() gives every real process.

    The agent-settings lookup (proposal_writer_service._active_agent_settings) and company_profile.load() open their
    own sessions on the module engine instead of the caller's. Left alone, that engine is whatever
    settings.database_url names relative to the current directory: backend/proposer.db, gitignored, populated with
    stale rows on the owner's machine and created empty, without tables, on any other checkout. So the same test
    passed there and failed elsewhere with "no such table: agentconfig". Tests that build their own engine keep it;
    this one only answers code that reaches for the module engine, and a test may still swap in its own.
    """
    import app.core.db as db

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "engine", engine)
    yield
    engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def no_background_workers_and_no_comfy_key():
    """A test that starts the app (`with TestClient(app)`) must never start a real worker or hold the .env Comfy key.

    The attributes are set on the cached settings object, the one app.main reads, and put back afterwards. Environment
    variables are left alone, so tests that build Settings(_env_file=None) still see the code defaults.
    """
    settings = get_settings()
    names = ("visuals_worker_enabled", "adversarial_worker_enabled", "comfy_cloud_api_key")
    saved = {name: getattr(settings, name) for name in names}
    settings.visuals_worker_enabled = False
    settings.adversarial_worker_enabled = False
    settings.comfy_cloud_api_key = None
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(settings, name, value)


# Every writer profile name the suite resolves. The shipped allowlist is proposal-writer alone; the allowlist tests
# set it back to that themselves.
TEST_WRITER_PROFILES = "proposal-writer,ceo,origin-profile,test-profile,kimi-writer,default,envprofile,agentprofile"


@pytest.fixture(autouse=True)
def hermes_test_gateway(monkeypatch, tmp_path):
    """Every test sees a configured (fake) Hermes gateway: the resolver needs a base URL and a key.

    Tests that need the unconfigured state delete these variables themselves and clear the settings cache.
    The worker flags are re-applied because clearing the cache builds a fresh Settings object.
    """
    monkeypatch.setenv("HERMES_API_BASE", "http://gateway.test:8643")
    monkeypatch.setenv("HERMES_API_KEY", "test-hermes-key")
    monkeypatch.setenv("HERMES_API_KEY_FILE", str(tmp_path / "missing-hermes.env"))
    monkeypatch.setenv("HERMES_WRITER_PROFILES", TEST_WRITER_PROFILES)
    for name in ("HERMES_PROFILE", "HERMES_MODEL_ALIAS", "HERMES_TIMEOUT_SECONDS", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    settings = get_settings()
    settings.visuals_worker_enabled = False
    settings.adversarial_worker_enabled = False
    settings.comfy_cloud_api_key = None
    yield
    get_settings.cache_clear()
