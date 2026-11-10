# backend/tests/test_estimation_evidence_integrity.py
"""Whole-branch review fixes: trace hash, missing trace, bind-time re-hash, artifacts hash, agent exceptions."""
import json
import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.core.db import get_session, make_engine
from app.estimation.canonical import canonical_json, sha256_of
from app.main import app
from app.models import Client, Proposal
from app.models.engine_run import EngineRun
from app.models.estimation_evidence import EngineRunTrace, ImmutablePayloadError
from app.services.engine_pricing import ConflictError
from app.services.engine_runs import service
from app.services.estimation_evidence.findings import evidence_findings
from app.services.estimation_evidence.replay import replay_run
from tests.engine_run_fixtures import synthetic_input
from tests.test_engine_run_baseline_binding import _baseline, snapshot_for


@pytest.fixture
def db():
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Acme build")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        yield session, proposal


@pytest.fixture
def http(db):
    session, proposal = db
    app.dependency_overrides[get_session] = lambda: session
    try:
        yield TestClient(app), f"/api/v1/proposals/{proposal.id}"
    finally:
        app.dependency_overrides.clear()


def _raw(session, sql, **params):
    session.execute(text(sql), params)
    session.commit()
    session.expire_all()


def _adopted(session, proposal, **capacity):
    run = service.create_run(session, proposal.id, synthetic_input(**capacity))
    service.adopt(session, proposal.id, run.id)
    return run


def _unselectable(run) -> str:
    return next(r["row_id"] for r in run.outputs["client"]["menu"] if r.get("priced") and r.get("selectable") is False)


def _codes(session, run) -> dict:
    return {f.code: f for f in evidence_findings(session, session.get(EngineRun, run.id))}


# --- I1: the trace hash is checked -------------------------------------------------------------------------------

def test_trace_edited_out_of_band_is_altered_and_blocks(db, http) -> None:
    session, proposal = db
    run = _adopted(session, proposal)
    trace = session.get(EngineRunTrace, run.id)
    nodes = json.loads(trace.nodes_json)
    nodes[0]["note"] = "edited"  # reconciles fine, but no longer matches the recorded sha256
    _raw(session, "UPDATE engine_run_trace SET nodes_json = :n WHERE run_id = :i", n=canonical_json(nodes), i=run.id.hex)
    found = _codes(session, run)
    assert found["trace_altered"].severity == "block" and "recorded sha256" in found["trace_altered"].message
    assert "trace_reconciliation" not in found
    with pytest.raises(ConflictError, match="trace_altered"):
        service.set_offer(session, proposal.id, run.id, "R1@30")
    client, base = http
    body = client.get(f"{base}/engine-runs/{run.id}/calculations").json()
    assert body["trace_status"] == "altered" and body["nodes"] == [] and "recorded sha256" in body["reason"]


@pytest.mark.parametrize("nodes_json, rehash", [
    ("{not json", False),
    ('[{"node_id": "x"}]', True),  # hash matches, node does not validate
])
def test_malformed_trace_is_a_finding_not_a_500(db, http, nodes_json, rehash) -> None:
    session, proposal = db
    run = _adopted(session, proposal)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    sha = sha256_of(json.loads(nodes_json)) if rehash else "x"
    _raw(session, "UPDATE engine_run_trace SET nodes_json = :n, sha256 = :s WHERE run_id = :i",
         n=nodes_json, s=sha, i=run.id.hex)
    client, base = http
    status = client.get(f"{base}/engine-offer")
    assert status.status_code == 200
    assert "trace_altered" in {f["code"] for f in status.json()["findings"]}
    calc = client.get(f"{base}/engine-runs/{run.id}/calculations")
    assert calc.status_code == 200 and calc.json()["trace_status"] == "altered"


def test_bad_decimal_in_a_rehashed_trace_is_altered(db) -> None:
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    nodes = json.loads(session.get(EngineRunTrace, run.id).nodes_json)
    nodes[0]["output"]["value"] = "not-a-number"
    _raw(session, "UPDATE engine_run_trace SET nodes_json = :n, sha256 = :s WHERE run_id = :i",
         n=canonical_json(nodes), s=sha256_of(nodes), i=run.id.hex)
    assert "InvalidOperation" in _codes(session, run)["trace_altered"].message


def test_rehashed_trace_still_reconciles(db) -> None:
    """A trace edited and re-hashed passes the hash check and is caught by reconciliation."""
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    nodes = json.loads(session.get(EngineRunTrace, run.id).nodes_json)
    for n in nodes:
        if n["node_id"] == "effort.base_total":
            n["node_id"] = "effort.base_totalX"
    _raw(session, "UPDATE engine_run_trace SET nodes_json = :n, sha256 = :s WHERE run_id = :i",
         n=canonical_json(nodes), s=sha256_of(nodes), i=run.id.hex)
    found = _codes(session, run)
    assert "trace_altered" not in found and found["trace_reconciliation"].severity == "block"


# --- I2: a missing trace is said ---------------------------------------------------------------------------------

def test_schema2_run_without_trace_warns_with_the_error(db, monkeypatch) -> None:
    session, proposal = db

    def broken(*a, **k):
        raise RuntimeError("trace exploded")

    monkeypatch.setattr("app.services.engine_runs.pipeline.build_trace", broken)
    run = service.create_run(session, proposal.id, synthetic_input())
    assert session.get(EngineRunTrace, run.id) is None
    found = _codes(session, run)
    assert found["trace_missing"].severity == "warn" and "trace exploded" in found["trace_missing"].message
    assert not any(f.severity == "block" for f in found.values())


def test_deleted_trace_row_warns(db) -> None:
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    _raw(session, "DELETE FROM engine_run_trace WHERE run_id = :i", i=run.id.hex)
    assert _codes(session, run)["trace_missing"].message == "The run has no calculation trace."


# --- I3: bind time and replay re-hash the baseline and its snapshot ----------------------------------------------

def _bound(session, proposal):
    data = synthetic_input()
    baseline, snap = _baseline(session, proposal, data, snapshot_for(data))
    return data.model_copy(update={"baseline_id": baseline.id}), baseline, snap


@pytest.mark.parametrize("sql, message", [
    ("UPDATE estimate_baseline SET requirements_json = '[]'", "requirements no longer match"),
    ("UPDATE estimate_baseline SET boundary = 'Something else'", "frozen canonical_sha256"),
    ("UPDATE proposaldefinitionsnapshot SET text = text || ' edited'", "definition_hash"),
])
def test_tampered_baseline_or_snapshot_refuses_bind_and_replay(db, http, sql, message) -> None:
    session, proposal = db
    data, baseline, _ = _bound(session, proposal)
    run = service.create_run(session, proposal.id, data)
    assert replay_run(session, proposal.id, run.id).status == "reproduced"
    _raw(session, sql)
    with pytest.raises(ValueError, match=message):
        service.create_run(session, proposal.id, data)
    client, base = http
    refused = client.post(f"{base}/engine-runs", json=json.loads(data.model_dump_json()))
    assert refused.status_code == 409 and message in refused.json()["detail"]
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and message in result.reason


def test_no_baseline_reads_the_hashed_inputs(db) -> None:
    session, proposal = db
    data, baseline, _ = _bound(session, proposal)
    run = service.create_run(session, proposal.id, data)
    assert "no_baseline" not in _codes(session, run)
    _raw(session, "UPDATE engine_run SET baseline_id = NULL WHERE id = :i", i=run.id.hex)  # what SET NULL leaves
    assert "no_baseline" not in _codes(session, run)


# --- I4: versions and artifacts are hashed -----------------------------------------------------------------------

def test_artifacts_sha256_is_set_exposed_and_immutable(db, http) -> None:
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    expected = sha256_of({"versions": json.loads(run.versions_json), "artifacts": json.loads(run.artifacts_json)})
    assert run.artifacts_sha256 == expected
    client, base = http
    assert client.get(f"{base}/engine-runs/{run.id}").json()["artifacts_sha256"] == expected
    run.artifacts_sha256 = "x"
    session.add(run)
    with pytest.raises(ImmutablePayloadError, match="artifacts_sha256"):
        session.commit()
    session.rollback()


# --- I5: an exception entered over MCP is flagged ----------------------------------------------------------------

@pytest.mark.parametrize("channel, flagged", [("mcp", True), ("ui", False)])
def test_exception_by_agent_warns(db, http, channel, flagged) -> None:
    session, proposal = db
    run = _adopted(session, proposal, resources_max=6)
    service.set_offer(session, proposal.id, run.id, _unselectable(run), exception_reason="owner said so",
                      channel=channel)
    client, base = http
    findings = {f["code"]: f for f in client.get(f"{base}/engine-offer").json()["findings"]}
    assert ("exception_by_agent" in findings) is flagged
    if flagged:
        assert findings["exception_by_agent"]["severity"] == "warn"
        assert "not confirmed by the owner" in findings["exception_by_agent"]["message"]


# --- fold-ins ----------------------------------------------------------------------------------------------------

def test_tampered_archived_constants_are_a_reason_not_a_500(db, http) -> None:
    session, proposal = db
    run = _adopted(session, proposal)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    entry = json.loads(run.artifacts_json)["files"][0]
    sha = entry["sha256"]
    _raw(session, "UPDATE estimation_artifact SET content = :c WHERE sha256 = :s", c=b"constants: [: bad", s=sha)
    client, base = http
    status = client.get(f"{base}/engine-offer")
    assert status.status_code == 200
    found = {f["code"]: f for f in status.json()["findings"]}
    assert "do not load" in found["unverified_constants"]["message"]
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable"
    assert entry["name"] in result.reason and "content hash does not match the manifest" in result.reason


def test_refused_offer_is_logged_without_text(db, caplog) -> None:
    session, proposal = db
    run = _adopted(session, proposal, resources_max=6)
    _raw(session, "UPDATE engine_run_trace SET sha256 = 'x' WHERE run_id = :i", i=run.id.hex)
    with caplog.at_level(logging.INFO, logger="app.services.engine_runs.service"):
        with pytest.raises(ConflictError):
            service.set_offer(session, proposal.id, run.id, _unselectable(run), exception_reason="secret reason")
    (record,) = [r for r in caplog.records if "engine offer refused" in r.getMessage()]
    message = record.getMessage()
    assert str(proposal.id) in message and str(run.id) in message and "trace_altered" in message
    assert "secret reason" not in message
