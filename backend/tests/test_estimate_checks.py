# backend/tests/test_estimate_checks.py
"""Independent checks, reconciliation and the correlated diagnostic label (MET-07)."""
import json
from decimal import Decimal as D
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlmodel import select

from app.models import ImmutablePayloadError
from app.models.engine_run import EngineRun
from app.models.estimate_check import EstimateCheck, EstimateCheckReconciliation
from app.models.estimation_evidence import EstimateAuditEvent
from app.models.proposal import Proposal
from app.services.engine_pricing import ConflictError
from app.services.engine_runs import service
from app.services.estimation_evidence.checks import (CheckInput, independence, list_checks, reconcile_check,
                                                     record_check)
from tests.test_mixed_estimate import JUDGED, REJ, delivery_package
from tests.test_mixed_pipeline import db, mixed_input  # noqa: F401  (db is a fixture)
from tests.test_engine_run_routes import api  # noqa: F401  (fixture)


def check_data(total, **over) -> CheckInput:
    pkg = delivery_package().model_dump(mode="json")
    pkg.update(package_id="WP-010", title="Independent bottom-up", covers=["delivery.ci_cd"], lines=[{
        "coverage_key": "delivery.ci_cd", "role": "devops", "quantity": str(total), "unit": "hour",
        "hours_per_unit": "1", "basis": JUDGED}])
    values = {"method": "bottom_up", "author": "Second estimator", "authored_independently": True,
              "shared_inputs": ["requirements_baseline"], "package": pkg}
    values.update(over)
    return CheckInput.model_validate(values)


def p50(run) -> D:
    return D(json.loads(run.outputs_json)["estimate"]["hours"]["P50"])


def ratio(run, factor) -> D:
    return (p50(run) * D(factor)).quantize(D("0.01"))


def mixed_run(session, proposal):
    run = service.create_run(session, proposal.id, mixed_input())
    assert run.status == "complete", run.reason
    return run


def test_record_independent_bottom_up_check(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    total = ratio(run, "1.1")
    check = record_check(session, proposal.id, run.id, check_data(total), "mcp")
    assert D(check.total_hours) == total and D(check.primary_p50_hours) == p50(run)
    assert abs(D(check.divergence) - D("0.1")) < D("0.001")
    assert check.divergence == str((abs(total - p50(run)) / p50(run)).quantize(D("0.0001")))
    assert (check.status, check.independence, check.threshold, check.channel) == (
        "within_threshold", "independent", "0.15", "mcp")
    assert check.payload_sha256 and json.loads(check.payload_json)["package"]["package_id"] == "WP-010"


def test_divergent_check_needs_reconciliation(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    check = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.5")), "mcp")
    assert check.status == "divergent"
    assert list_checks(session, proposal.id, run.id)[0]["state"] == "divergent_unreconciled"
    resolution = reconcile_check(session, proposal.id, check.id, "The check omitted testing effort.",
                                 "revise_primary", "ui")
    shown = list_checks(session, proposal.id, run.id)[0]
    assert shown["state"] == "reconciled" and shown["latest_reconciliation"]["id"] == str(resolution.id)
    assert shown["latest_reconciliation"]["action"] == "revise_primary"


def test_reconciliations_newest_first_and_bad_input(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    check = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.5")), "mcp")
    reconcile_check(session, proposal.id, check.id, "First view.", "accept_primary", "mcp")
    reconcile_check(session, proposal.id, check.id, "Second view.", "accept_check_conditional", "mcp")
    shown = list_checks(session, proposal.id, run.id)[0]
    assert [r["explanation"] for r in shown["reconciliations"]] == ["Second view.", "First view."]
    assert shown["latest_reconciliation"]["explanation"] == "Second view."
    for bad in ("Costs 500 hours more.", "  ", "x" * 1001):
        with pytest.raises(ValueError):
            reconcile_check(session, proposal.id, check.id, bad, "accept_primary", "mcp")
    with pytest.raises(ValueError):
        reconcile_check(session, proposal.id, check.id, "Fine.", "ignore", "mcp")
    with pytest.raises(LookupError):
        reconcile_check(session, uuid4(), check.id, "Fine.", "accept_primary", "mcp")


def test_within_threshold_check_has_nothing_to_reconcile(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    check = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.05")), "mcp")
    with pytest.raises(ConflictError):
        reconcile_check(session, proposal.id, check.id, "Not needed.", "accept_primary", "mcp")


def test_shared_function_list_is_dependent(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    data = check_data(ratio(run, "1.1"), shared_inputs=["requirements_baseline", "function_list"])
    assert independence(data) == "dependent"
    assert record_check(session, proposal.id, run.id, data, "mcp").independence == "dependent"
    assert independence(check_data(10, authored_independently=False)) == "dependent"
    assert independence(check_data(10, shared_inputs=[])) == "independent"


def test_check_input_validation():
    with pytest.raises(ValidationError):
        check_data(10, method="analogy")  # package is bottom_up
    with pytest.raises(ValidationError):
        check_data(10, author="")
    with pytest.raises(ValidationError):
        check_data(10, author="x" * 121)
    with pytest.raises(ValidationError):
        check_data(10, shared_inputs=["gut_feel"])


def test_check_on_incomplete_run_conflicts(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    stopped = EngineRun(proposal_id=proposal.id, status="needs_review", reason="x", inputs_json="{}",
                        outputs_json=run.outputs_json, versions_json="{}")
    session.add(stopped)
    session.commit()
    with pytest.raises(ConflictError):
        record_check(session, proposal.id, stopped.id, check_data(10), "mcp")


def test_check_on_other_proposals_run_404(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    other = Proposal(client_id=proposal.client_id, title="Other")
    session.add(other)
    session.commit()
    with pytest.raises(LookupError):
        record_check(session, other.id, run.id, check_data(10), "mcp")
    with pytest.raises(LookupError):
        list_checks(session, other.id, run.id)


def test_threshold_comes_from_the_runs_archived_catalog(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    manifest = json.loads(run.artifacts_json)
    assert manifest["method_files"]
    check = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.1")), "mcp")
    assert check.threshold == "0.15"
    bare = EngineRun(proposal_id=proposal.id, status="complete", inputs_json=run.inputs_json,
                     outputs_json=run.outputs_json, versions_json=run.versions_json)  # no archive: the live catalog
    session.add(bare)
    session.commit()
    assert record_check(session, proposal.id, bare.id, check_data(ratio(bare, "1.1")), "mcp").threshold == "0.15"


def test_check_rows_immutable(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    check = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.5")), "mcp")
    resolution = reconcile_check(session, proposal.id, check.id, "Why.", "accept_primary", "mcp")
    for row, attr, value in ((check, "status", "within_threshold"), (resolution, "action", "revise_primary")):
        setattr(row, attr, value)
        with pytest.raises(ImmutablePayloadError):
            session.commit()
        session.rollback()


def test_audit_events_written(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    check = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.5")), "mcp")
    reconcile_check(session, proposal.id, check.id, "Why.", "accept_primary", "ui")
    events = session.exec(select(EstimateAuditEvent).where(EstimateAuditEvent.entity == "check")
                          .order_by(EstimateAuditEvent.created_at)).all()
    assert [(e.action, e.channel, e.entity_id) for e in events] == [
        ("check_create", "mcp", str(check.id)), ("check_reconcile", "ui", str(check.id))]


def test_correlated_diagnostic_labelled(db):  # noqa: F811
    session, proposal = db
    run = mixed_run(session, proposal)
    out = json.loads(run.outputs_json)
    diagnostic = out["internal"]["correlated_diagnostic"]
    assert diagnostic["independence"] == "correlated_diagnostic" and diagnostic["rho"] == "0.3"
    assert set(diagnostic["percentiles"]) == {"P50", "P70", "P80"}
    assert D(diagnostic["percentiles"]["P50"]) < D(diagnostic["percentiles"]["P80"])
    assert "not an independent check" in diagnostic["note"] and diagnostic["mean"] and diagnostic["sigma"]
    assert out["internal"]["gate"]["meaning"] == (
        "agreement between repeated identification runs is repeatability, not independent validation")
    assert "meaning" not in out["gate"] and "correlated_diagnostic" not in json.dumps(out["client"])
    assert session.exec(select(EstimateCheck)).all() == []  # a diagnostic is not a check


def test_legacy_outputs_have_no_diagnostic(db):  # noqa: F811
    from tests.engine_run_fixtures import synthetic_input
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    internal = json.loads(run.outputs_json)["internal"]
    assert "correlated_diagnostic" not in internal and "meaning" not in internal["gate"]


def test_migration_0012_up_down():
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.pool import StaticPool
    from sqlmodel import SQLModel

    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0012_estimate_checks.py"
    spec = importlib.util.spec_from_file_location("rev0012", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ("0012", "0011")

    engine = create_engine("sqlite://", poolclass=StaticPool)
    tables = [t for name, t in SQLModel.metadata.tables.items() if not name.startswith("estimate_check")]
    SQLModel.metadata.create_all(engine, tables=tables)
    new = {"estimate_check", "estimate_check_reconciliation"}
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        inspector = inspect(connection)
        assert new <= set(inspector.get_table_names())
        for name in new:
            assert {c["name"] for c in inspector.get_columns(name)} == {
                c.name for c in SQLModel.metadata.tables[name].columns}
        assert {fk["referred_table"] for fk in inspector.get_foreign_keys("estimate_check")} == {"proposal", "engine_run"}
        assert {fk["options"].get("ondelete") for fk in inspector.get_foreign_keys("estimate_check_reconciliation")} == {"CASCADE"}
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert not new & set(inspect(connection).get_table_names())


# --- routes --------------------------------------------------------------------------------------------------

def _route_run(api):  # noqa: F811
    http, proposal = api
    created = http.post(f"/api/v1/proposals/{proposal.id}/engine-runs",
                        json=json.loads(mixed_input().model_dump_json()))
    assert created.status_code == 201, created.text
    run = created.json()
    return http, proposal, run


def _body(http, proposal, run, factor) -> dict:
    p = D(http.get(f"/api/v1/proposals/{proposal.id}/engine-runs/{run['id']}").json()["outputs"]["estimate"]["hours"]["P50"])
    return json.loads(check_data((p * D(factor)).quantize(D("0.01"))).model_dump_json())


def test_check_routes_round_trip(api):  # noqa: F811
    http, proposal, run = _route_run(api)
    base = f"/api/v1/proposals/{proposal.id}"
    created = http.post(f"{base}/engine-runs/{run['id']}/checks", json=_body(http, proposal, run, "1.5"))
    assert created.status_code == 201, created.text
    check = created.json()
    assert check["status"] == "divergent" and check["state"] == "divergent_unreconciled"
    assert check["independence"] == "independent" and check["latest_reconciliation"] is None
    rec = http.post(f"{base}/estimate-checks/{check['id']}/reconcile",
                    json={"explanation": "Check left out testing.", "action": "revise_primary"})
    assert rec.status_code == 201 and rec.json()["action"] == "revise_primary"
    listed = http.get(f"{base}/engine-runs/{run['id']}/checks").json()
    assert [c["id"] for c in listed] == [check["id"]]
    assert listed[0]["state"] == "reconciled" and listed[0]["latest_reconciliation"]["id"] == rec.json()["id"]


def test_check_routes_errors(api):  # noqa: F811
    http, proposal, run = _route_run(api)
    base = f"/api/v1/proposals/{proposal.id}"
    other = f"/api/v1/proposals/{uuid4()}"
    body = _body(http, proposal, run, "1.1")
    assert http.post(f"{other}/engine-runs/{run['id']}/checks", json=body).status_code == 404
    assert http.get(f"{other}/engine-runs/{run['id']}/checks").status_code == 404
    assert http.post(f"{base}/engine-runs/{uuid4()}/checks", json=body).status_code == 404
    assert http.post(f"{other}/estimate-checks/{uuid4()}/reconcile",
                     json={"explanation": "x", "action": "accept_primary"}).status_code == 404
    assert http.post(f"{base}/engine-runs/{run['id']}/checks", json={**body, "method": "analogy"}).status_code == 422
    check = http.post(f"{base}/engine-runs/{run['id']}/checks", json=body).json()
    assert check["state"] == "within_threshold"
    nothing = http.post(f"{base}/estimate-checks/{check['id']}/reconcile",
                        json={"explanation": "Not needed.", "action": "accept_primary"})
    assert nothing.status_code == 409
    assert http.post(f"{base}/estimate-checks/{check['id']}/reconcile",
                     json={"explanation": "x", "action": "nope"}).status_code == 422
