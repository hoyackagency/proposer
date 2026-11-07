# backend/tests/test_engine_run_routes.py
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.db import get_session
from app.main import app
from app.models import Client, Proposal
from tests.engine_run_fixtures import synthetic_input


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        client = Client(company_name="Acme")
        s.add(client)
        s.commit()
        proposal = Proposal(client_id=client.id, title="Acme")
        s.add(proposal)
        s.commit()
        s.refresh(proposal)
        app.dependency_overrides[get_session] = lambda: s
        try:
            yield TestClient(app), proposal
        finally:
            app.dependency_overrides.clear()


def body() -> dict:
    return json.loads(synthetic_input().model_dump_json())


def test_create_list_get_adopt_offer_and_client_view(api) -> None:
    http, proposal = api
    base = f"/api/v1/proposals/{proposal.id}"
    created = http.post(f"{base}/engine-runs", json=body())
    assert created.status_code == 201, created.text
    run = created.json()
    assert run["status"] == "complete" and run["outputs"]["client"]["menu"]
    listed = http.get(f"{base}/engine-runs").json()
    assert [r["id"] for r in listed] == [run["id"]] and listed[0]["p70_hours"]
    assert http.get(f"{base}/engine-runs/{run['id']}").json()["id"] == run["id"]
    assert http.put(f"{base}/engine-offer", json={"run_id": run["id"], "row_id": "R1@30"}).status_code == 409
    assert http.post(f"{base}/engine-runs/{run['id']}/adopt").json()["adopted"] is True
    assert http.put(f"{base}/engine-offer", json={"run_id": run["id"], "row_id": "R1@30"}).json() == {"run_id": run["id"], "row_id": "R1@30"}
    view = http.get(f"{base}/engine-runs/{run['id']}/client-view").json()
    assert view["priced_percentile"] == 70 and "internal" not in view
    assert http.get(f"/api/v1/proposals/{proposal.id}").json()["engine_offer"] == {"run_id": run["id"], "row_id": "R1@30"}


def test_bad_input_is_422_and_stores_nothing(api) -> None:
    http, proposal = api
    bad = body()
    bad["runs"] = bad["runs"][:2]
    assert http.post(f"/api/v1/proposals/{proposal.id}/engine-runs", json=bad).status_code == 422
    assert http.get(f"/api/v1/proposals/{proposal.id}/engine-runs").json() == []


def test_unknown_ids_and_conflicts(api) -> None:
    http, proposal = api
    missing = "00000000-0000-0000-0000-000000000000"
    assert http.post(f"/api/v1/proposals/{missing}/engine-runs", json=body()).status_code == 404
    assert http.get(f"/api/v1/proposals/{proposal.id}/engine-runs/{missing}").status_code == 404
    data = body()
    data["classifications"] = [[c for c in run if c["item_id"] != "EP-R-001-1"] for run in data["classifications"]]
    failed = http.post(f"/api/v1/proposals/{proposal.id}/engine-runs", json=data).json()
    assert failed["status"] == "needs_review"
    assert http.post(f"/api/v1/proposals/{proposal.id}/engine-runs/{failed['id']}/adopt").status_code == 409


def test_offer_status_endpoint(api) -> None:
    http, proposal = api
    base = f"/api/v1/proposals/{proposal.id}"
    assert http.get(f"{base}/engine-offer").json() == {"offer": None, "stale_reason": None, "draft_run_mismatch": False, "milestones": [], "applies": True, "findings": []}
    run = http.post(f"{base}/engine-runs", json=body()).json()
    http.post(f"{base}/engine-runs/{run['id']}/adopt")
    http.put(f"{base}/engine-offer", json={"run_id": run["id"], "row_id": "R1@30"})
    status = http.get(f"{base}/engine-offer").json()
    assert status["stale_reason"] is None and status["milestones"][0]["id"] == "M1"
    assert http.get("/api/v1/proposals/00000000-0000-0000-0000-000000000000/engine-offer").status_code == 404


def test_clear_offer_endpoint(api) -> None:
    http, proposal = api
    base = f"/api/v1/proposals/{proposal.id}"
    run = http.post(f"{base}/engine-runs", json=body()).json()
    http.post(f"{base}/engine-runs/{run['id']}/adopt")
    http.put(f"{base}/engine-offer", json={"run_id": run["id"], "row_id": "R1@30"})
    assert http.delete(f"{base}/engine-offer").json() == {"offer": None}
    assert http.get(f"{base}/engine-offer").json()["offer"] is None
    assert http.get(base).json()["engine_offer"] is None
    assert http.delete(f"{base}/engine-offer").status_code == 200  # idempotent
    assert http.delete("/api/v1/proposals/00000000-0000-0000-0000-000000000000/engine-offer").status_code == 404
