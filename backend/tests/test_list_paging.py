"""GET /proposals and GET /clients: optional q, limit and offset (the MCP list tools page with them)."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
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


@pytest.fixture
def client(session):
    app.dependency_overrides[get_session] = lambda: session
    yield TestClient(app)
    app.dependency_overrides.clear()


def _seed(session):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    clients = []
    for i, name in enumerate(["Acme Corp", "Beta LLC", "Gamma Acme"]):
        c = Client(company_name=name, created_at=base + timedelta(days=i))
        session.add(c)
        clients.append(c)
    session.commit()
    for i, title in enumerate(["Portal rebuild", "Data platform", "Portal phase 2", "Audit"]):
        session.add(Proposal(client_id=clients[0].id, title=title, created_at=base + timedelta(days=i)))
    session.commit()


def test_proposals_default_returns_all(client, session):
    _seed(session)
    assert [p["title"] for p in client.get("/api/v1/proposals").json()] == [
        "Audit", "Portal phase 2", "Data platform", "Portal rebuild"]


def test_proposals_limit_offset_and_q(client, session):
    _seed(session)
    assert [p["title"] for p in client.get("/api/v1/proposals", params={"limit": 2}).json()] == ["Audit", "Portal phase 2"]
    assert [p["title"] for p in client.get("/api/v1/proposals", params={"limit": 2, "offset": 2}).json()] == [
        "Data platform", "Portal rebuild"]
    assert [p["title"] for p in client.get("/api/v1/proposals", params={"q": "portal"}).json()] == [
        "Portal phase 2", "Portal rebuild"]
    # the client's name matches too: all four belong to Acme Corp
    assert len(client.get("/api/v1/proposals", params={"q": "acme corp"}).json()) == 4
    assert client.get("/api/v1/proposals", params={"q": "beta"}).json() == []


def test_clients_limit_offset_and_q(client, session):
    _seed(session)
    assert [c["company_name"] for c in client.get("/api/v1/clients").json()] == ["Gamma Acme", "Beta LLC", "Acme Corp"]
    assert [c["company_name"] for c in client.get("/api/v1/clients", params={"limit": 1, "offset": 1}).json()] == ["Beta LLC"]
    assert [c["company_name"] for c in client.get("/api/v1/clients", params={"q": "acme"}).json()] == [
        "Gamma Acme", "Acme Corp"]


def test_limit_bounds(client, session):
    assert client.get("/api/v1/proposals", params={"limit": 0}).status_code == 422
    assert client.get("/api/v1/clients", params={"limit": 1001}).status_code == 422
