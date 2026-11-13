"""client.account_id, proposal.account_id and proposal.opportunity_id: the links to the shared core schema (NRST-17)."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api.deps import get_session
from app.api.routes import clients as clients_route
from app.api.routes import proposals as proposals_route
from app.main import app
from app.models.client import CLIENT_INTERNAL_FIELDS
from app.services.core_accounts import normalize_domain


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _any_msa_template(monkeypatch):
    """Creating a proposal checks that its MSA template file exists; these tests are not about that."""
    monkeypatch.setattr(proposals_route, "_validate_msa_template", lambda name: None)


def api(session) -> TestClient:
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def test_client_is_created_unlinked_on_a_database_without_core(session) -> None:
    # SQLite has no core schema: the lookup steps aside and the client is still created.
    created = api(session).post("/api/v1/clients", json={"company_name": "Acme", "website": "https://acme.com"})

    assert created.status_code == 200
    assert created.json()["account_id"] is None


def test_client_takes_the_account_resolved_from_its_website(session, monkeypatch) -> None:
    account_id = uuid4()
    seen = {}

    def resolve(db, *, name, domain):
        seen.update(name=name, domain=domain)
        return account_id

    monkeypatch.setattr(clients_route, "resolve_account_id", resolve)
    created = api(session).post("/api/v1/clients", json={"company_name": "Acme", "website": "https://acme.com"}).json()

    assert created["account_id"] == str(account_id)
    assert seen == {"name": "Acme", "domain": "https://acme.com"}


def test_an_account_given_by_the_caller_is_kept_without_a_lookup(session, monkeypatch) -> None:
    account_id = uuid4()
    monkeypatch.setattr(clients_route, "resolve_account_id", lambda *a, **k: pytest.fail("looked up"))

    created = api(session).post(
        "/api/v1/clients", json={"company_name": "Acme", "website": "acme.com", "account_id": str(account_id)}
    ).json()

    assert created["account_id"] == str(account_id)


def test_proposal_inherits_its_clients_account_and_carries_the_opportunity(session) -> None:
    account_id, opportunity_id = uuid4(), uuid4()
    http = api(session)
    client = http.post("/api/v1/clients", json={"company_name": "Acme", "account_id": str(account_id)}).json()

    proposal = http.post(
        "/api/v1/proposals",
        json={"client_id": client["id"], "title": "Portal", "opportunity_id": str(opportunity_id)},
    ).json()

    assert proposal["account_id"] == str(account_id)
    assert proposal["opportunity_id"] == str(opportunity_id)
    assert http.get(f"/api/v1/proposals/{proposal['id']}").json()["opportunity_id"] == str(opportunity_id)


def test_proposal_for_an_unlinked_client_has_no_account(session) -> None:
    http = api(session)
    client = http.post("/api/v1/clients", json={"company_name": "Acme"}).json()

    proposal = http.post("/api/v1/proposals", json={"client_id": client["id"], "title": "Portal"}).json()

    assert proposal["account_id"] is None
    assert proposal["opportunity_id"] is None


def test_the_account_id_stays_out_of_the_text_sent_to_the_writer() -> None:
    assert "account_id" in CLIENT_INTERNAL_FIELDS


def test_a_website_is_reduced_to_its_bare_domain() -> None:
    assert normalize_domain("https://www.Acme.com/about") == "acme.com"
    assert normalize_domain("not a website") is None
