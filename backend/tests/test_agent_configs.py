"""agentconfig.agent_key is unique: a duplicate create or rename answers 409, and the seeder matches on the key alone."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.core.db as db
from app.api.deps import get_session
from app.main import app
from app.models import AgentConfig

CONFLICT = {"detail": "agent_key already exists"}


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


def api(session) -> TestClient:
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def test_create_duplicate_agent_key_409(session) -> None:
    client = api(session)
    assert client.post("/api/v1/agent-configs", json={"name": "One", "agent_key": "dup"}).status_code == 200
    second = client.post("/api/v1/agent-configs", json={"name": "Two", "agent_key": "dup"})
    assert second.status_code == 409 and second.json() == CONFLICT
    assert len(session.exec(select(AgentConfig).where(AgentConfig.agent_key == "dup")).all()) == 1


def test_patch_onto_existing_agent_key_409(session) -> None:
    client = api(session)
    client.post("/api/v1/agent-configs", json={"name": "One", "agent_key": "first"})
    other = client.post("/api/v1/agent-configs", json={"name": "Two", "agent_key": "second"}).json()
    response = client.patch(f"/api/v1/agent-configs/{other['id']}", json={"agent_key": "first"})
    assert response.status_code == 409 and response.json() == CONFLICT
    assert client.patch(f"/api/v1/agent-configs/{other['id']}", json={"name": "Renamed"}).status_code == 200


def test_seeder_matches_on_key_only(monkeypatch) -> None:
    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    monkeypatch.setattr(db, "engine", engine)
    try:
        db.init_db()
        with Session(engine) as s:
            row = s.exec(select(AgentConfig).where(AgentConfig.agent_key == "proposal_writer")).one()
            row.name = "Renamed By The Owner"
            s.add(row)
            s.commit()
        db.init_db()
        with Session(engine) as s:
            rows = s.exec(select(AgentConfig).where(AgentConfig.agent_key == "proposal_writer")).all()
    finally:
        engine.dispose()
    assert [r.name for r in rows] == ["Renamed By The Owner"]


def test_company_profile_is_not_an_agent_config(session) -> None:
    client = api(session)
    assert client.post("/api/v1/agent-configs", json={"name": "P", "agent_key": "company_profile"}).status_code == 400
    other = client.post("/api/v1/agent-configs", json={"name": "W", "agent_key": "writer"}).json()
    assert client.patch(f"/api/v1/agent-configs/{other['id']}", json={"agent_key": "company_profile"}).status_code == 400
