"""Test-session setup shared by every test module."""

import threading

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from app.core.config import get_settings


@pytest.fixture(autouse=True)
def isolated_global_engine(monkeypatch):
    """app.core.db.engine is a fresh in-memory database with the schema init_db() gives every real process.

    Code without a request session of its own (the init_db seeders, the startup status thread, the db_session fixture
    below) opens its sessions on the module engine. Left alone, that engine is whatever
    settings.database_url names relative to the current directory: backend/proposer.db, gitignored, populated with
    stale rows on the owner's machine and created empty, without tables, on any other checkout. So the same test
    passed there and failed elsewhere with "no such table: agentconfig". Tests that build their own engine keep it;
    this one only answers code that reaches for the module engine, and a test may still swap in its own.

    It comes from make_engine like every engine, so SQLite enforces foreign keys here as Postgres does in production.
    """
    import app.core.db as db

    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "engine", engine)
    yield
    # The app lifespan's status thread ("llm-status-log", app/main.py) reads agent settings through this one shared
    # in-memory SQLite connection. A test that starts and stops the app at once leaves it mid-query, and disposing the
    # engine under it segfaults the sqlite3 layer (4 of 40 runs of test_app_startup.py on the base commit). Let it finish.
    for thread in threading.enumerate():
        if thread.name == "llm-status-log" and thread.is_alive():
            thread.join(timeout=30)
    engine.dispose()


@pytest.fixture(autouse=True)
def hoyack_settings(isolated_global_engine, request):
    """The module engine holds the seeded Hoyack settings (the null row), as init_db leaves a real database.

    A test that builds its own engine calls tests.settings_fixtures.seed_hoyack_settings(engine) itself; a test marked
    `unseeded` starts with no settings row at all.
    """
    if request.node.get_closest_marker("unseeded"):
        return
    import app.core.db as db
    from tests.settings_fixtures import seed_hoyack_settings

    seed_hoyack_settings(db.engine)


@pytest.fixture(autouse=True)
def _organization_kinds(monkeypatch):
    """app.core.auth.organization_kind answers from tests.settings_fixtures.KINDS: the unit suite has no `core`.

    ACME and GLOBEX are internal, CLIENT_ORG a client, any other organization unknown. tests/test_auth_postgres.py,
    which has the real `core`, overrides this fixture with one of the same name that does nothing.
    """
    from app.core import auth
    from tests.settings_fixtures import KINDS

    monkeypatch.setattr(auth, "organization_kind", lambda organization_id: KINDS.get(organization_id))
    monkeypatch.setattr(auth, "organization_name", lambda organization_id: None)


@pytest.fixture(autouse=True)
def _organization_owners(monkeypatch):
    """app.services.owners answers from tests.settings_fixtures.OWNERS and PEOPLE: the unit suite has no `core`.
    tests/test_auth_postgres.py, which has the real `core`, overrides this fixture with one of the same name."""
    from app.services import owners
    from tests.settings_fixtures import OWNERS, PEOPLE

    monkeypatch.setattr(owners, "organization_owner", lambda session, organization_id: OWNERS.get(organization_id))
    monkeypatch.setattr(owners, "membership_of_person",
                        lambda session, organization_id, person_id: PEOPLE.get((organization_id, person_id)))


@pytest.fixture(autouse=True)
def _organization_plans(monkeypatch):
    """app.core.auth.organization_plan and organization_entitlement answer None, as they do with sign-in off: the unit
    suite has no `core`, so a test that turns sign-in on would otherwise ask SQLite for `core.organization_plan`. No
    plan means no generation limit. tests/test_generation_usage.py sets plans itself, and it and
    tests/test_auth_postgres.py, which has the real `core`, override this fixture with one of the same name that does
    nothing.
    """
    from app.core import auth

    monkeypatch.setattr(auth, "organization_plan", lambda organization_id: None)
    monkeypatch.setattr(auth, "organization_entitlement", lambda organization_id: None)


@pytest.fixture
def db_session(isolated_global_engine):
    """A session on the test's module engine, for code that reads through the caller's session (WS15)."""
    from sqlmodel import Session

    import app.core.db as db

    with Session(db.engine) as session:
        yield session


@pytest.fixture(autouse=True)
def no_comfy_credits_hold():
    """The ten-minute hold after a Comfy 402 (visuals.service.credits_exhausted) is process-wide state.

    A test that provokes a 402 would otherwise leave Generate and Regenerate answering 409 for every test after it,
    including the pipeline scenarios, which call Generate over HTTP without the visual_db fixture. So every test starts
    with the marker clear.
    """
    from app.services.visuals import service

    service.clear_credits_marker()


@pytest.fixture(autouse=True)
def writer_event_log_in_tmp(monkeypatch, tmp_path):
    """The writer's JSONL event log goes under tmp_path, never backend/logs/proposal_writer.jsonl.

    That file had grown to 25 MB of test events on the owner's machine. GENERATION_LOG_PATH is repointed before any
    event; the rotating handler follows the path (proposal_writer_service._generation_log_handler), so nothing a test
    logs reaches the real file. A test that wants to read the log repoints it again to a path of its own.
    """
    from app.services import proposal_writer_service as writer

    monkeypatch.setattr(writer, "GENERATION_LOG_PATH", tmp_path / "logs" / "proposal_writer.jsonl")


@pytest.fixture(autouse=True)
def generated_documents_in_tmp(monkeypatch, tmp_path):
    """Exports go under tmp_path, never backend/generated_documents.

    Every export is a new file named by its row (WS15), so a test that exported into the configured default directory
    would leave a new file there on every run. The environment variable outlives hermes_test_gateway's cache clear (a
    fresh Settings reads it); the attribute covers the Settings object already cached. A test that wants another
    directory sets it again or passes output_dir.
    """
    directory = str(tmp_path / "generated_documents")
    monkeypatch.setenv("GENERATED_DOCUMENTS_DIR", directory)
    monkeypatch.setattr(get_settings(), "generated_documents_dir", directory)


@pytest.fixture(scope="session", autouse=True)
def no_background_workers_and_no_comfy_key():
    """A test that starts the app (`with TestClient(app)`) must never start a real worker or hold the .env Comfy key.

    The attributes are set on the cached settings object, the one app.main reads, and put back afterwards. Environment
    variables are left alone, so tests that build Settings(_env_file=None) still see the code defaults.
    """
    settings = get_settings()
    names = ("visuals_worker_enabled", "adversarial_worker_enabled", "comfy_cloud_api_key", "conch_inbox_worker_enabled",
             "write_worker_enabled")
    saved = {name: getattr(settings, name) for name in names}
    settings.visuals_worker_enabled = False
    settings.adversarial_worker_enabled = False
    settings.comfy_cloud_api_key = None
    settings.conch_inbox_worker_enabled = False
    settings.write_worker_enabled = False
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
    for name in ("HERMES_PROFILE", "HERMES_MODEL_ALIAS", "HERMES_TIMEOUT_SECONDS", "GOV_SECTION_WORKERS",
                 "GOV_SECTION_REASONING_EFFORT", "PRICING_REASONING_EFFORT", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    # FB-32 (12-05): the preview HTML cache goes under tmp_path, never backend/client_assets, and no test starts a
    # background preview warm-up unless it switches it on (a warm-up thread on the shared in-memory SQLite connection
    # would race the test's own session). The variables outlive a test's own settings cache clear.
    monkeypatch.setenv("PREVIEW_CACHE_DIR", str(tmp_path / "preview-cache"))
    monkeypatch.setenv("PREVIEW_WARMUP_ENABLED", "false")
    get_settings.cache_clear()
    settings = get_settings()
    settings.visuals_worker_enabled = False
    settings.adversarial_worker_enabled = False
    settings.comfy_cloud_api_key = None
    settings.conch_inbox_worker_enabled = False
    settings.write_worker_enabled = False
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def app_log_in_tmp(monkeypatch, tmp_path):
    """configure() writes logs/app.log under tmp_path, and the root logger comes back as it was.

    Starting the app (`with TestClient(app)`) calls app.core.logging.configure(), which would otherwise write into
    backend/logs/app.log and leave stderr/file handlers and an INFO level on the root logger for every later test.
    """
    import logging

    from app.core import logging as app_logging

    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    monkeypatch.setattr(app_logging, "APP_LOG_PATH", tmp_path / "logs" / "app.log")
    yield
    for handler in list(root.handlers):
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    for handler in handlers:
        if handler not in root.handlers:
            root.addHandler(handler)
    root.setLevel(level)
