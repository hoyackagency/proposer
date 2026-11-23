"""Shared helpers for the settings store tests (Unified Settings step 3).

Import the names a test needs, fixtures included (``from tests.settings_fixtures import http  # noqa: F401``); there is
no ``pytest_plugins`` entry. ``KINDS`` is what the autouse fake of ``app.core.auth.organization_kind`` in conftest.py
answers: ACME and GLOBEX are internal organizations, CLIENT_ORG a client, any other id unknown.
"""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from northstar_auth import Person, Principal
from sqlmodel import Session, select

from app.core import auth
from app.core.config import get_settings
from app.main import app
from app.models import Client, Proposal, SettingsEvent
from app.services.settings_store import Actor

ACME, GLOBEX, CLIENT_ORG = uuid4(), uuid4(), uuid4()
KINDS: dict[UUID, str] = {ACME: "internal", GLOBEX: "internal", CLIENT_ORG: "client"}
OLIVE = Actor(str(uuid4()), "Olive Owner")

_PRINCIPAL_HEADER = "X-Test-Principal"


def events(session: Session) -> list[SettingsEvent]:
    """Every settings event, by organization and then version."""
    return list(session.exec(select(SettingsEvent).order_by(SettingsEvent.organization_id, SettingsEvent.version)).all())


def make_proposal(session: Session, organization_id: UUID | None) -> Proposal:
    """A committed proposal of the organization, with a client of the same organization (fk_proposal_organization_client)."""
    client = Client(company_name="Acme", organization_id=organization_id)
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Settings test", organization_id=organization_id)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal


def person(role: str, organization_id: UUID = ACME) -> Principal:
    """A signed-in person of the organization with the role."""
    someone = Person(person_id=uuid4(), email=f"{role}@acme.test", display_name=f"{role.title()} Person",
                     platform_role="user")
    return Principal(person=someone, organization_id=organization_id, organization_slug="acme", role=role, via="user")


def key(role: str = "member", organization_id: UUID = ACME) -> Principal:
    """One of this app's machine keys (`prop_`), with no person."""
    return Principal(person=None, organization_id=organization_id, organization_slug="acme", role=role, via="api_key")


def bound_key(role: str = "member", organization_id: UUID = ACME) -> Principal:
    """A membership-bound (private-only) Updraft key: it acts for one person. ``role`` is the key's own role; pass the
    bound membership's role to ``signed_in(principal, membership_role=...)``."""
    someone = Person(person_id=uuid4(), email="bound@acme.test", display_name="Bound Person", platform_role="user")
    return Principal(person=someone, organization_id=organization_id, organization_slug="acme", role=role, via="api_key")


@pytest.fixture
def http():
    """A client of the app with sign-in off, on the test's in-memory module engine (conftest isolated_global_engine).

    The request session is the app's own get_session on that engine, so a request sees what db_session wrote and a
    signed-in request keeps its organization scope.
    """
    app.dependency_overrides.clear()
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


class _Auth:
    """Stands in for northstar-auth: each client sends the id of its principal in a test header."""

    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}
        self.bound_roles: dict[str, str] = {}

    def get_principal(self, request) -> Principal:
        return self.principals[request.headers[_PRINCIPAL_HEADER]]

    def check_app(self, principal: Principal, app_key: str, *_needed) -> None:
        return None

    def membership(self, _session, organization_id: UUID, *, person_id: UUID | None = None, **_):
        """core.active_membership as the principal's role makes it (the unit suite has no `core`)."""
        for principal in self.principals.values():
            if principal.person is not None and principal.person.person_id == person_id \
                    and principal.organization_id == organization_id:
                return SimpleNamespace(id=None, role=principal.role)
        return None

    def bound(self, _session, bearer: str, organization_id: UUID, person_id: UUID):
        """The membership a bound key is tied to, as signed_in(..., membership_role=...) set it (no real key here)."""
        principal = self.principals.get(bearer)
        if principal is None or principal.organization_id != organization_id or principal.person is None \
                or principal.person.person_id != person_id:
            return None
        return SimpleNamespace(id=None, role=self.bound_roles[bearer])


@pytest.fixture
def signed_in(http, monkeypatch):
    """signed_in(principal) -> a client whose every request is that principal's, with sign-in on.

    For a membership-bound key (``bound_key()``) pass ``membership_role``, the role of the membership the key is tied
    to: the client then sends a bearer, and require_caller's bound_membership answers with that role.

    As tests/test_auth_routes.py does: SUPABASE_URL is set and get_auth answers with the principal. A person's
    membership is the principal's role, so require_caller's membership check passes without `core`. Several clients
    may be live in one test; each keeps its own principal.
    """
    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    real_get_auth = auth.get_auth  # the cache is the real one's, as in sign_in_on
    real_get_auth.cache_clear()
    fake = _Auth()
    monkeypatch.setattr(auth, "get_auth", lambda: fake)
    monkeypatch.setattr(auth, "resolve_membership", fake.membership)
    monkeypatch.setattr(auth, "bound_membership", fake.bound)

    def sign_in(principal: Principal, membership_role: str | None = None) -> TestClient:
        name = str(len(fake.principals))
        fake.principals[name] = principal
        headers = {_PRINCIPAL_HEADER: name}
        if membership_role is not None:
            fake.bound_roles[name] = membership_role
            headers["Authorization"] = f"Bearer {name}"
        return TestClient(app, headers=headers)

    yield sign_in
    real_get_auth.cache_clear()
