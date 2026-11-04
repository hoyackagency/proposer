# backend/tests/test_estimation_routes.py
import csv
import io
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.db import get_session
from app.main import app
from app.models import Client, Proposal
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.services.proposal_definition import definition_digest
from tests.engine_run_fixtures import synthetic_input
from tests.test_engine_run_baseline_binding import snapshot_for


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        client = Client(company_name="Acme")
        s.add(client)
        s.commit()
        proposal = Proposal(client_id=client.id, title="Acme")
        other = Proposal(client_id=client.id, title="Other")
        s.add(proposal)
        s.add(other)
        s.commit()
        for p in (proposal, other):
            s.refresh(p)
        app.dependency_overrides[get_session] = lambda: s
        try:
            yield TestClient(app), proposal, other, s
        finally:
            app.dependency_overrides.clear()


def baseline_body(session, proposal, data) -> dict:
    text = snapshot_for(data)
    snap = ProposalDefinitionSnapshot(proposal_id=proposal.id, text=text, manifest_json="[]",
                                      definition_hash=definition_digest(text, []))
    session.add(snap)
    session.commit()
    session.refresh(snap)
    return {"purpose": "budget", "maturity": "apd", "validity_conditions": "90 days", "owner": "Brandon",
            "boundary": "Web app", "definition_snapshot_id": str(snap.id),
            "requirements": json.loads(data.model_dump_json())["requirements"]}


def bound_run(api):
    http, proposal, other, s = api
    data = synthetic_input()
    base = f"/api/v1/proposals/{proposal.id}"
    created = http.post(f"{base}/estimate-baselines", json=baseline_body(s, proposal, data))
    assert created.status_code == 201
    baseline = created.json()
    assert baseline["preview_sha256"] and baseline["status"] == "working"
    frozen = http.post(f"{base}/estimate-baselines/{baseline['id']}/freeze",
                       json={"expected_sha256": baseline["preview_sha256"]})
    assert frozen.status_code == 200 and frozen.json()["status"] == "frozen"
    payload = json.loads(data.model_dump_json())
    payload["baseline_id"] = baseline["id"]
    run = http.post(f"{base}/engine-runs", json=payload)
    assert run.status_code == 201, run.text
    return http, proposal, other, s, baseline, run.json()


def test_round_trip_calculations_verify_replay(api) -> None:
    http, proposal, _, _, baseline, run = bound_run(api)
    base = f"/api/v1/proposals/{proposal.id}"
    assert run["baseline_id"] == baseline["id"] and run["schema_version"] == 2
    assert run["legacy_evidence_status"] == "assessed" and run["inputs_sha256"] and run["outputs_sha256"]
    calc = http.get(f"{base}/engine-runs/{run['id']}/calculations").json()
    assert calc["trace_status"] == "recorded" and calc["total"] > 0 and calc["reconciliation"] == []
    assert len(calc["nodes"]) == min(calc["total"], 200)
    assert http.get(f"{base}/engine-runs/{run['id']}/verify").json()["status"] == "intact"
    assert http.post(f"{base}/engine-runs/{run['id']}/replay").json()["status"] == "reproduced"
    assert http.get(f"{base}/estimate-baselines").json()[0]["id"] == baseline["id"]
    assert http.get(f"{base}/estimate-baselines/{baseline['id']}").json()["status"] == "frozen"


def test_node_drill_returns_children_and_paging(api) -> None:
    http, proposal, _, _, _, run = bound_run(api)
    url = f"/api/v1/proposals/{proposal.id}/engine-runs/{run['id']}/calculations"
    everything = http.get(url, params={"limit": 1000}).json()
    nodes = everything["nodes"]
    parent = next(n for n in nodes if any(i.get("from_node") == n["node_id"] for m in nodes for i in m["inputs"]))
    expected = [m["node_id"] for m in nodes if any(i.get("from_node") == parent["node_id"] for i in m["inputs"])]
    drilled = http.get(url, params={"node_id": parent["node_id"], "limit": 1000}).json()
    assert drilled["node"]["node_id"] == parent["node_id"] and drilled["node"]["children"] == expected and expected
    assert http.get(url, params={"node_id": "nope"}).status_code == 404
    assert http.get(url, params={"limit": 1001}).status_code == 422
    page = http.get(url, params={"offset": 1, "limit": 2}).json()
    assert [n["node_id"] for n in page["nodes"]] == [n["node_id"] for n in nodes[1:3]] and page["offset"] == 1


def test_csv_export(api) -> None:
    http, proposal, _, _, _, run = bound_run(api)
    url = f"/api/v1/proposals/{proposal.id}/engine-runs/{run['id']}/calculations"
    total = http.get(url).json()["total"]
    response = http.get(url, params={"format": "csv", "limit": 1000})
    assert response.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == ["node_id", "formula_id", "output_value", "output_unit", "display_value", "evidence_status",
                       "use_status", "calibration_status", "inputs"]
    assert len(rows) - 1 == min(total, 1000)
    assert isinstance(json.loads(rows[1][8]), list)


def test_legacy_run_without_trace(api) -> None:
    http, proposal, _, s, _, run = bound_run(api)
    from app.models.estimation_evidence import EngineRunTrace

    s.delete(s.get(EngineRunTrace, __import__("uuid").UUID(run["id"])))
    s.commit()
    body = http.get(f"/api/v1/proposals/{proposal.id}/engine-runs/{run['id']}/calculations").json()
    assert body["nodes"] == [] and body["trace_status"] == "not_recorded"


def test_wrong_proposal_is_404_everywhere(api) -> None:
    http, proposal, other, _, baseline, run = bound_run(api)
    base = f"/api/v1/proposals/{other.id}"
    rid, bid = run["id"], baseline["id"]
    for method, path, body in [
        ("get", f"/estimate-baselines/{bid}", None),
        ("post", f"/estimate-baselines/{bid}/review", {"expected_version": 1}),
        ("post", f"/estimate-baselines/{bid}/freeze", {"expected_sha256": "x"}),
        ("get", f"/engine-runs/{rid}/calculations", None),
        ("get", f"/engine-runs/{rid}/verify", None),
        ("post", f"/engine-runs/{rid}/replay", None),
    ]:
        response = getattr(http, method)(base + path, **({"json": body} if body else {}))
        assert response.status_code == 404, (method, path, response.text)
    missing = f"/api/v1/proposals/{uuid4()}"
    assert http.get(f"{missing}/estimate-baselines").status_code == 404
    assert http.get(f"{missing}/estimate-audit").status_code == 404


def test_stale_freeze_is_409_with_current_hash(api) -> None:
    http, proposal, _, s, _, _ = bound_run(api)
    base = f"/api/v1/proposals/{proposal.id}"
    working = http.post(f"{base}/estimate-baselines", json=baseline_body(s, proposal, synthetic_input())).json()
    stale = http.post(f"{base}/estimate-baselines/{working['id']}/freeze", json={"expected_sha256": "0" * 64})
    assert stale.status_code == 409 and working["preview_sha256"] in stale.json()["detail"]
    review = http.post(f"{base}/estimate-baselines/{working['id']}/review", json={"expected_version": 99})
    assert review.status_code == 409 and "current_version is 1" in review.json()["detail"]


def test_supersede_and_audit_channel(api) -> None:
    http, proposal, _, s, baseline, _ = bound_run(api)
    base = f"/api/v1/proposals/{proposal.id}"
    body = baseline_body(s, proposal, synthetic_input())
    new = http.post(f"{base}/estimate-baselines/{baseline['id']}/supersede", json=body,
                    headers={"X-Proposer-Channel": "mcp"})
    assert new.status_code == 201 and new.json()["revision"] == 2
    http.post(f"{base}/estimate-baselines", json=body)  # no header: ui
    events = http.get(f"{base}/estimate-audit").json()
    assert [e["channel"] for e in events][:3] == ["ui", "mcp", "mcp"]
    assert events[0]["created_at"] >= events[-1]["created_at"]
    assert {e["entity"] for e in events} == {"baseline"}
    assert http.get(f"{base}/estimate-audit", params={"entity": "offer"}).json() == []
    assert len(http.get(f"{base}/estimate-audit", params={"limit": 2}).json()) == 2
    assert http.get(f"{base}/estimate-audit", params={"limit": 1001}).status_code == 422
