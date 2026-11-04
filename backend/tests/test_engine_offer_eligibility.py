# backend/tests/test_engine_offer_eligibility.py
import json

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

from app.core.db import make_engine
from app.models import Client, Proposal
from app.models.engine_run import EngineRun
from app.models.estimation_evidence import EstimateAuditEvent
from app.services.engine_pricing import ConflictError, offer_status
from app.services.engine_runs import service
from app.services.estimation_evidence.findings import evidence_findings
from tests.engine_run_fixtures import synthetic_input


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


def _adopted(session, proposal, **capacity):
    run = service.create_run(session, proposal.id, synthetic_input(**capacity))
    service.adopt(session, proposal.id, run.id)
    return run


def _unselectable(run) -> str:
    return next(r["row_id"] for r in run.outputs["client"]["menu"] if r.get("priced") and r.get("selectable") is False)


def _events(session):
    return session.exec(select(EstimateAuditEvent).where(EstimateAuditEvent.entity == "offer")).all()


def test_selectable_row_offers_without_reason(db) -> None:
    session, proposal = db
    run = _adopted(session, proposal)
    offer = service.set_offer(session, proposal.id, run.id, "R1@30")
    assert offer == {"run_id": str(run.id), "row_id": "R1@30"}
    (event,) = _events(session)
    assert event.action == "set" and json.loads(event.detail_json)["selectable"] is True


def test_owner_review_row_needs_a_reason(db) -> None:
    session, proposal = db
    run = _adopted(session, proposal, resources_max=6)
    row = _unselectable(run)
    with pytest.raises(ValueError, match=f"row {row} needs owner review: send exception_reason to offer it"):
        service.set_offer(session, proposal.id, run.id, row)
    assert _events(session) == []
    offer = service.set_offer(session, proposal.id, run.id, row, exception_reason="client approved a larger team",
                              channel="mcp")
    assert offer["exception"]["reason"] == "client approved a larger team"
    assert offer["exception"]["channel"] == "mcp" and offer["exception"]["recorded_at"]
    session.refresh(proposal)
    assert proposal.engine_offer == offer
    (event,) = _events(session)
    detail = json.loads(event.detail_json)
    assert detail["exception_reason"] == "client approved a larger team" and detail["selectable"] is False
    assert event.channel == "mcp"


def test_blank_reason_is_not_a_reason(db) -> None:
    session, proposal = db
    run = _adopted(session, proposal, resources_max=6)
    with pytest.raises(ValueError, match="needs owner review"):
        service.set_offer(session, proposal.id, run.id, _unselectable(run), exception_reason="   ")


def test_offer_on_altered_run_is_refused(db) -> None:
    session, proposal = db
    run = _adopted(session, proposal, resources_max=6)
    session.connection().exec_driver_sql("UPDATE engine_run SET outputs_sha256 = 'x' WHERE id = ?",
                                         (run.id.hex,))
    session.expire_all()
    with pytest.raises(ConflictError, match="the run payload was altered; it cannot be offered"):
        service.set_offer(session, proposal.id, run.id, _unselectable(run), exception_reason="because")
    assert evidence_findings(session, session.get(EngineRun, run.id))[0].code == "payload_altered"


def test_existing_offer_on_unselectable_row_still_renders(db) -> None:
    session, proposal = db
    run = _adopted(session, proposal, resources_max=6)
    proposal.engine_offer_json = json.dumps({"run_id": str(run.id), "row_id": _unselectable(run)})  # pre-change shape
    session.add(proposal)
    session.commit()
    view, reason = offer_status(session, proposal)
    assert view is not None and reason is None
    assert "exception" not in proposal.engine_offer


def test_findings_for_unbound_legacy_run(db) -> None:
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    codes = {f.code for f in evidence_findings(session, run)}
    assert "no_baseline" in codes and "legacy_not_assessed" not in codes
    legacy = EngineRun(proposal_id=proposal.id, schema_version=1, status=run.status, inputs_json=run.inputs_json,
                       outputs_json=run.outputs_json, versions_json=run.versions_json)
    session.add(legacy)
    session.commit()
    found = {f.code: f for f in evidence_findings(session, legacy)}
    assert {"no_baseline", "legacy_not_assessed"} <= set(found)
    assert found["legacy_not_assessed"].severity == "info"
    assert set(found) == {"no_baseline", "legacy_not_assessed"}  # no trace on a legacy run: nothing more to say
    from app.models.estimation_evidence import EngineRunTrace

    trace = session.get(EngineRunTrace, run.id)
    session.add(EngineRunTrace(run_id=legacy.id, nodes_json=trace.nodes_json, sha256=trace.sha256, node_count=trace.node_count))
    session.commit()
    again = {f.code: f for f in evidence_findings(session, legacy)}
    assert "live constants registry" in again["unverified_constants"].message


def test_adopted_single_run_and_unverified_constants(db) -> None:
    session, proposal = db
    data = synthetic_input()
    from app.services.engine_runs.schemas import AdoptRun

    data = data.model_copy(update={"adopt": AdoptRun(run=1, reason="runs 2 and 3 were truncated")})
    run = service.create_run(session, proposal.id, data)
    found = {f.code: f for f in evidence_findings(session, run)}
    assert found["adopted_single_run"].severity == "warn"
    assert "repeatability, not validation" in found["adopted_single_run"].message
    assert found["unverified_constants"].ids and found["unverified_constants"].severity == "warn"
    assert not any(f.severity == "block" for f in found.values())


def test_adopt_and_clear_write_audit_events(db) -> None:
    session, proposal = db
    run = _adopted(session, proposal)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    service.clear_offer(session, proposal.id, channel="mcp")
    actions = [(e.entity, e.action, e.channel) for e in session.exec(select(EstimateAuditEvent)).all()]
    assert ("run", "adopt", "ui") in actions and ("offer", "clear", "mcp") in actions


def test_offer_status_route_lists_findings_and_exception(db) -> None:
    from fastapi.testclient import TestClient

    from app.core.db import get_session
    from app.main import app

    session, proposal = db
    app.dependency_overrides[get_session] = lambda: session
    try:
        http = TestClient(app)
        base = f"/api/v1/proposals/{proposal.id}"
        assert http.get(f"{base}/engine-offer").json()["findings"] == []
        run = _adopted(session, proposal, resources_max=6)
        row = _unselectable(run)
        refused = http.put(f"{base}/engine-offer", json={"run_id": str(run.id), "row_id": row})
        assert refused.status_code == 409 and "needs owner review" in refused.json()["detail"]
        ok = http.put(f"{base}/engine-offer", json={"run_id": str(run.id), "row_id": row, "exception_reason": "approved"},
                      headers={"X-Proposer-Channel": "mcp"})
        assert ok.status_code == 200
        status = http.get(f"{base}/engine-offer").json()
        assert status["exception"]["reason"] == "approved" and status["exception"]["channel"] == "mcp"
        assert {"no_baseline"} <= {f["code"] for f in status["findings"]}
        assert set(status["findings"][0]) == {"code", "severity", "message", "ids"}
    finally:
        app.dependency_overrides.clear()


def test_corrupt_trace_blocks_offer_even_with_reason(db) -> None:
    session, proposal = db
    run = _adopted(session, proposal, resources_max=6)
    session.connection().exec_driver_sql(
        "UPDATE engine_run_trace SET nodes_json = replace(nodes_json, 'effort.base_total', 'effort.base_totalX')")
    session.expire_all()
    assert any(f.code == "trace_altered" for f in evidence_findings(session, run))  # no longer matches its sha256
    with pytest.raises(ConflictError, match="trace_altered"):
        service.set_offer(session, proposal.id, run.id, _unselectable(run), exception_reason="because")
    with pytest.raises(ConflictError, match="trace_altered"):
        service.set_offer(session, proposal.id, run.id, "R1@30")


def test_offer_status_goes_stale_when_run_altered_later(db) -> None:
    session, proposal = db
    run = _adopted(session, proposal)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    session.refresh(proposal)
    assert offer_status(session, proposal)[0] is not None
    session.connection().exec_driver_sql("UPDATE engine_run SET outputs_sha256 = 'x' WHERE id = ?", (run.id.hex,))
    session.expire_all()
    assert offer_status(session, proposal) == (None, "the offered engine run's payload was altered; re-run the engines")


def test_adopt_records_the_cleared_offer(db) -> None:
    session, proposal = db
    run = _adopted(session, proposal)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    other = service.create_run(session, proposal.id, synthetic_input())
    service.adopt(session, proposal.id, other.id)
    events = [e for e in session.exec(select(EstimateAuditEvent)).all() if e.entity == "run" and e.entity_id == str(other.id)]
    assert json.loads(events[0].detail_json)["cleared_offer"] == {"run_id": str(run.id), "row_id": "R1@30"}


def test_untouched_legacy_schema1_offer_still_renders(db) -> None:
    session, proposal = db
    base = service.create_run(session, proposal.id, synthetic_input())
    legacy = EngineRun(proposal_id=proposal.id, schema_version=1, status=base.status, inputs_json=base.inputs_json,
                       outputs_json=base.outputs_json, versions_json=base.versions_json, adopted=True)
    assert legacy.inputs_sha256 is None and legacy.outputs_sha256 is None
    session.add(legacy)
    proposal.engine_offer_json = json.dumps({"run_id": str(legacy.id), "row_id": "R1@30"})
    session.add(proposal)
    session.commit()
    view, reason = offer_status(session, proposal)
    assert view is not None and reason is None and view.row["row_id"] == "R1@30"
