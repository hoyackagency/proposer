"""Deal source on clients, the legal-gap view, and the two list filters (spec 2026-10-18-ws17)."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api.deps import get_session
from app.main import app
from app.models import Client, Proposal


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


def api(session) -> TestClient:
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def test_create_and_read_source_fields(session) -> None:
    body = {"company_name": "Acme Upwork Lead", "source": "upwork", "source_id": "~021234567890"}
    created = api(session).post("/api/v1/clients", json=body).json()
    assert created["source"] == "upwork" and created["source_id"] == "~021234567890"
    assert created["legal_fields_missing"] == ["entity_type", "formation_jurisdiction", "address"]
    patched = api(session).patch(f"/api/v1/clients/{created['id']}", json={"entity_type": "corporation", "address": "1 Main St"}).json()
    assert patched["legal_fields_missing"] == ["formation_jurisdiction"]


def test_list_filter_incomplete_and_422_on_unknown_value(session) -> None:
    complete = Client(company_name="Done Co", entity_type="LLC", formation_jurisdiction="Texas", address="2 Main St")
    gap = Client(company_name="Gap Co", address="   ")
    session.add_all([complete, gap]); session.commit()
    names = [c["company_name"] for c in api(session).get("/api/v1/clients", params={"legal_fields": "incomplete"}).json()]
    assert names == ["Gap Co"]
    assert api(session).get("/api/v1/clients", params={"legal_fields": "complete-ish"}).status_code == 422


def test_proposals_filter_by_client(session) -> None:
    a, b = Client(company_name="A"), Client(company_name="B")
    session.add_all([a, b]); session.commit()
    session.add_all([Proposal(client_id=a.id, title="A1"), Proposal(client_id=a.id, title="A2"), Proposal(client_id=b.id, title="B1")]); session.commit()
    titles = {p["title"] for p in api(session).get("/api/v1/proposals", params={"client_id": str(a.id)}).json()}
    assert titles == {"A1", "A2"}
    assert api(session).get("/api/v1/proposals", params={"client_id": str(uuid4())}).json() == []


def test_migration_adds_source_columns_to_an_old_client_table(monkeypatch) -> None:
    from app.core import db as core_db
    old = create_engine("sqlite://")
    with old.begin() as conn:
        conn.execute(text("CREATE TABLE client (id VARCHAR PRIMARY KEY, company_name VARCHAR NOT NULL)"))
    monkeypatch.setattr(core_db, "engine", old)
    core_db._ensure_client_legal_columns()
    with old.connect() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(client)"))}
    assert {"legal_name", "entity_type", "formation_jurisdiction", "source", "source_id"} <= cols
