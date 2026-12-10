"""Sign-in on /api/v1 (NRST-26), without a database of identities: which routes ask for a caller, what the API does
with sign-in off, how a refusal reads, the role a method takes, and the machine keys. tests/test_auth_postgres.py
runs the real check against `core`."""

import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from northstar_auth import Principal

from app.core import auth
from app.core.config import get_settings
from app.main import app
from app.services import api_credentials

# Routes that take no caller, on purpose. Anything else under /api/v1 without one fails the test below.
PUBLIC = {
    ("GET", "/api/v1/assets/fonts/{filename}"),   # a stylesheet cannot send a header
    ("POST", "/api/v1/integrations/conch/events"),  # signed by Conch (app/services/conch_signature.py)
    # Signed by Sales-Funnel-Hub, with the organization id in the signature (app/services/sales_funnel.py).
    ("POST", "/api/v1/integrations/sales-funnel-hub/handoffs"),
    ("GET", "/api/v1/integrations/sales-funnel-hub/handoffs/offerings/{offering_id}"),
    ("GET", "/api/v1/integrations/sales-funnel-hub/handoffs/{handoff_id}"),
    ("GET", "/api/v1/integrations/sales-funnel-hub/handoffs/{handoff_id}/documents/{document_id}"),
    # Authenticated by the platform status key, app/core/status_key.py.
    ("GET", "/api/v1/integrations/status"),
    ("POST", "/api/v1/integrations/status/{integration}/test"),
}


def _api_operations() -> set[tuple[str, str]]:
    """Every (method, path) under /api/v1, from the OpenAPI document: included routers are not listed on app.routes."""
    return {(method.upper(), path) for path, operations in app.openapi()["paths"].items()
            if path.startswith("/api/v1") for method in operations}


@pytest.fixture
def sign_in_on(monkeypatch):
    """Sign-in configured, as SUPABASE_URL does. The check itself is the real one unless a test replaces get_auth."""
    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    get_auth = auth.get_auth  # a test may put its own in its place; the cache is the real one's
    get_auth.cache_clear()
    yield
    get_auth.cache_clear()


def test_every_api_route_asks_for_a_caller_unless_listed_public(sign_in_on):
    """Called with no credentials, each route answers 401 before it looks at anything else, bar the public ones."""
    client = TestClient(app)
    operations = _api_operations()
    assert len(operations) > 100 and PUBLIC <= operations  # a public route that has gone leaves the list
    answered = {(method, path): client.request(method, path.replace("{", "").replace("}", "")).status_code
                for method, path in operations}
    assert {operation for operation, status in answered.items() if status != 401} == PUBLIC


def test_with_sign_in_off_the_api_is_open_and_says_so():
    client = TestClient(app)
    assert client.get("/api/v1/session").json() == {"auth": "off"}
    assert client.get("/api/v1/clients").status_code == 200


def test_a_request_without_a_bearer_is_a_401_in_the_detail_shape(sign_in_on):
    response = TestClient(app).get("/api/v1/clients")
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    body = response.json()
    assert body["code"] == "invalid_token" and isinstance(body["detail"], str)


def test_health_and_fonts_need_no_caller(sign_in_on):
    client = TestClient(app)
    assert client.get("/health").status_code == 200
    # The same answer under the API prefix, so the staging gateway reaches it at
    # /api/proposer/v1/health (staging plan 6 smoke).
    api_health = client.get("/api/v1/health")
    assert api_health.status_code == 200 and api_health.json() == {"status": "ok"}
    assert client.get("/api/v1/assets/fonts/none.ttf").status_code != 401


def test_the_conch_callback_is_not_asked_to_sign_in(sign_in_on):
    assert TestClient(app).post("/api/v1/integrations/conch/events", content=b"{}").status_code != 401


class _Auth:
    def __init__(self, role: str) -> None:
        self.principal = Principal(person=None, organization_id=uuid4(), organization_slug="acme", role=role,
                                   via="api_key")

    def get_principal(self, _request) -> Principal:
        return self.principal

    def check_app(self, principal: Principal, app_key: str) -> None:
        assert principal is self.principal
        self.checked = getattr(self, "checked", []) + [app_key]


def test_a_viewer_reads_and_is_refused_a_write(sign_in_on, monkeypatch):
    viewer = _Auth("viewer")
    monkeypatch.setattr(auth, "get_auth", lambda: viewer)
    client = TestClient(app)
    session = client.get("/api/v1/session").json()
    assert session["auth"] == "on" and session["role"] == "viewer" and session["person"] is None
    assert session["organization"] == {"id": str(viewer.principal.organization_id), "slug": "acme"}
    refused = client.post("/api/v1/clients", json={"company_name": "Acme"})
    assert refused.status_code == 403 and refused.json()["code"] == "insufficient_role"


def test_a_member_writes(sign_in_on, monkeypatch):
    member = _Auth("member")
    monkeypatch.setattr(auth, "get_auth", lambda: member)
    assert TestClient(app).post("/api/v1/clients", json={"company_name": "Acme"}).status_code != 403
    assert member.checked == ["proposer"]  # the app is checked once, by name


def test_startup_refuses_a_half_configured_sign_in(monkeypatch, caplog):
    from app.core import db

    settings = get_settings()
    with caplog.at_level(logging.WARNING, logger="app.core.auth"):
        auth.check_configuration(db.engine)
    assert "auth.off" in caplog.text
    monkeypatch.setattr(settings, "auth_required", True)
    with pytest.raises(RuntimeError, match="AUTH_REQUIRED"):
        auth.check_configuration(db.engine)
    monkeypatch.setattr(settings, "supabase_url", "https://project.supabase.test")
    with pytest.raises(RuntimeError, match="not a Postgres"):  # the suite's engine is SQLite
        auth.check_configuration(db.engine)


def test_a_key_resolves_until_it_is_revoked_or_expires(db_session):
    organization_id = uuid4()
    credential, key = api_credentials.create(db_session, organization_id, " updraft ", "member")
    db_session.commit()
    assert key.startswith("prop_") and len(key) == 45 and credential.name == "updraft"
    assert key not in (credential.key_prefix, credential.secret_hash)

    resolved = api_credentials.resolve_key(key)
    assert (resolved.organization_id, resolved.role, resolved.person_id) == (organization_id, "member", None)
    db_session.refresh(credential)
    assert credential.last_used_at is not None
    assert api_credentials.resolve_key(key[:-1] + ("A" if key[-1] != "A" else "B")) is None  # same prefix, other secret
    assert api_credentials.resolve_key("prop_unknown") is None

    api_credentials.revoke(db_session, credential.id)
    db_session.commit()
    assert api_credentials.resolve_key(key) is None

    _, expired = api_credentials.create(db_session, organization_id, "old", "viewer",
                                        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    db_session.commit()
    assert api_credentials.resolve_key(expired) is None


def test_a_key_is_for_a_member_or_a_viewer_and_has_a_name(db_session):
    with pytest.raises(ValueError):
        api_credentials.create(db_session, uuid4(), "boss", "owner")
    with pytest.raises(ValueError):
        api_credentials.create(db_session, uuid4(), "  ", "member")
