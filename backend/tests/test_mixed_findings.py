# backend/tests/test_mixed_findings.py
"""Coverage, method and check findings on mixed runs, and the per-run findings route (Phase 2, Task 11)."""
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

from app.estimation.methods.packages import WorkPackageInput
from app.schemas.company_profile import CompanyProfile
from app.services.company_profile import save_profile
from app.services.engine_runs import service
from app.services.estimation_evidence.checks import record_check
from app.services.estimation_evidence.findings import evidence_findings
from tests.engine_run_fixtures import synthetic_input
from tests.test_estimate_checks import check_data, ratio
from tests.test_mixed_estimate import delivery_package, security_package, sfp_package
from tests.test_mixed_pipeline import db, mixed_input  # noqa: F401  (db is a fixture)
from tests.test_engine_run_routes import api  # noqa: F401  (fixture)


def codes(session, run) -> dict:
    return {f.code: f for f in evidence_findings(session, run)}


def make(session, proposal, packages=None):
    run = service.create_run(session, proposal.id, mixed_input(packages))
    assert run.status == "complete", run.reason
    return run


def analogy_package(status: str) -> WorkPackageInput:
    data = {**delivery_package().model_dump(), "method": "analogy", "lines": [], "role_split": {"devops": D(1)},
            "comparables": [{"project_ref": "ACME-1", "version": "v2", "actual_hours": D(50), "actuals_status": status,
                             "scope_note": "same pipeline"}]}
    return WorkPackageInput.model_validate(data)


def test_coverage_gap_finding(db):  # noqa: F811
    session, proposal = db
    found = codes(session, make(session, proposal, [sfp_package(), security_package()]))
    gap = found["coverage_gap"]
    assert gap.severity == "warn" and gap.ids == ["delivery.ci_cd", "delivery.environments", "delivery.handoff"]


def test_complete_ledger_has_no_gap(db):  # noqa: F811
    session, proposal = db
    found = codes(session, make(session, proposal))
    assert "coverage_gap" not in found and "no_coverage_ledger" not in found


def test_incremental_overlap_finding(db):  # noqa: F811
    session, proposal = db
    run = make(session, proposal)
    # Exercise the mapping on the stored ledger shape: an overlap issue becomes a warn finding.
    outputs = run.outputs
    outputs["coverage"]["issues"].append({"code": "incremental_overlap", "severity": "warn", "coverage_key": "functional.test",
                                          "scope": "R-001", "package_ids": ["WP-001", "WP-002"],
                                          "message": "functional.test is owned by WP-001 and WP-002"})
    from app.services.estimation_evidence import findings as fm

    result = fm._method_findings(session, SimpleNamespace(schema_version=2, proposal_id=run.proposal_id, id=run.id,
                                                          outputs=outputs))
    overlap = {f.code: f for f in result}["incremental_overlap"]
    assert overlap.severity == "warn" and overlap.ids == ["functional.test@R-001"]


def test_coverage_excluded_finding(db):  # noqa: F811
    session, proposal = db
    run = make(session, proposal)
    outputs = run.outputs
    outputs["coverage"]["issues"].append({"code": "excluded", "severity": "info", "coverage_key": "delivery.handoff",
                                          "scope": "*", "package_ids": [], "message": "client takes the hand-off"})
    from app.services.estimation_evidence import findings as fm

    stub = SimpleNamespace(schema_version=2, proposal_id=run.proposal_id, id=run.id, outputs=outputs)
    excluded = {f.code: f for f in fm._method_findings(session, stub)}["coverage_excluded"]
    assert excluded.severity == "info" and excluded.ids == ["delivery.handoff"]


def test_judgment_packages_finding(db):  # noqa: F811
    session, proposal = db
    judged = codes(session, make(session, proposal))["judgment_packages"]
    assert judged.severity == "warn" and judged.ids == ["WP-002", "WP-003"]  # the SFP package is not listed
    assert "judgment alone" not in judged.message


def test_plain_sfp_package_is_not_judgment_package(db):  # noqa: F811
    session, proposal = db
    run = make(session, proposal, [sfp_package(), analogy_package("reviewed")])
    assert "judgment_packages" not in codes(session, run)


def test_unreviewed_comparable_finding(db):  # noqa: F811
    session, proposal = db
    found = codes(session, make(session, proposal, [sfp_package(), analogy_package("unreviewed"), security_package()]))
    assert found["analogy_unreviewed_actuals"].severity == "warn" and found["analogy_unreviewed_actuals"].ids == ["WP-002"]
    found = codes(session, make(session, proposal, [sfp_package(), analogy_package("reviewed"), security_package()]))
    assert "analogy_unreviewed_actuals" not in found


def test_no_independent_check_then_divergent_then_reconciled(db):  # noqa: F811
    session, proposal = db
    run = make(session, proposal)
    assert codes(session, run)["no_independent_check"].severity == "info"
    close = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.05")), "mcp")
    found = codes(session, run)
    assert "no_independent_check" not in found and "check_divergent_unreconciled" not in found
    far = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.5")), "mcp")
    divergent = codes(session, run)["check_divergent_unreconciled"]
    assert divergent.severity == "warn" and divergent.ids == [str(far.id)] and str(close.id) not in divergent.ids
    assert divergent.message == "commitment is held until the divergence is reconciled (spec 9.3); Phase 4 enforces this"
    from app.services.estimation_evidence.checks import reconcile_check

    reconcile_check(session, proposal.id, far.id, "The check left out testing.", "revise_primary", "mcp")
    assert "check_divergent_unreconciled" not in codes(session, run)


def test_agent_recorded_and_reconciled_checks_are_flagged(db):  # noqa: F811
    from app.services.estimation_evidence.checks import reconcile_check

    session, proposal = db
    run = make(session, proposal)
    ui = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.5")), "ui")
    found = codes(session, run)
    assert "check_recorded_by_agent" not in found and "check_reconciled_by_agent" not in found
    reconcile_check(session, proposal.id, ui.id, "Owner view.", "accept_primary", "ui")
    assert "check_reconciled_by_agent" not in codes(session, run)
    agent = record_check(session, proposal.id, run.id, check_data(ratio(run, "1.5")), "mcp")
    found = codes(session, run)
    assert found["check_recorded_by_agent"].severity == "warn" and found["check_recorded_by_agent"].ids == [str(agent.id)]
    assert found["check_recorded_by_agent"].message == (
        "An independent check was recorded by an agent over MCP; its independence is self-attested, "
        "not confirmed by the owner.")
    reconcile_check(session, proposal.id, agent.id, "Agent view.", "accept_primary", "mcp")
    flagged = codes(session, run)["check_reconciled_by_agent"]
    assert flagged.severity == "warn" and flagged.ids == [str(agent.id)]
    assert flagged.message == "A check divergence was reconciled by an agent over MCP, not confirmed by the owner."


def test_labor_cost_not_calculated_without_rates(db):  # noqa: F811
    session, proposal = db
    found = codes(session, make(session, proposal))
    assert found["labor_cost_not_calculated"].severity == "info"
    assert "no labor cost rates on the company profile" in found["labor_cost_not_calculated"].message
    save_profile(session, CompanyProfile(labor_cost_rates={"senior": 80, "engineer_qa": 50, "project_management": 60, "devops": 70}))
    assert "labor_cost_not_calculated" not in codes(session, make(session, proposal))


def test_no_coverage_ledger_for_schema_two_legacy_path(db):  # noqa: F811
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    found = codes(session, run)
    assert run.schema_version >= 2 and found["no_coverage_ledger"].severity == "info"
    assert not {"coverage_gap", "judgment_packages", "no_independent_check", "labor_cost_not_calculated"} & set(found)


def test_findings_route_for_unoffered_run(api):  # noqa: F811
    http, proposal = api
    base = f"/api/v1/proposals/{proposal.id}"
    created = http.post(f"{base}/engine-runs", json=mixed_input().model_dump(mode="json"))
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    body = http.get(f"{base}/engine-runs/{run_id}/findings").json()
    assert body["run_id"] == run_id and body["offered"] is False
    assert {"no_independent_check"} <= {f["code"] for f in body["findings"]}
    assert set(body["findings"][0]) == {"code", "severity", "message", "ids"}
    assert http.get(f"{base}/engine-runs/{uuid4()}/findings").status_code == 404
    assert http.get(f"/api/v1/proposals/{uuid4()}/engine-runs/{run_id}/findings").status_code == 404


def test_set_offer_not_blocked_by_warn_findings(db):  # noqa: F811
    session, proposal = db
    run = make(session, proposal, [sfp_package(), security_package()])
    found = codes(session, run)
    assert found["coverage_gap"].severity == "warn" and found["judgment_packages"].ids == ["WP-003"]
    assert not [f for f in found.values() if f.severity == "block"]
    service.adopt(session, proposal.id, run.id)
    row = next(r["row_id"] for r in run.outputs["client"]["menu"] if r["priced"] and r["selectable"])
    service.set_offer(session, proposal.id, run.id, row)
    session.refresh(proposal)
    assert proposal.engine_offer["run_id"] == str(run.id)
    assert codes(session, run)["coverage_gap"].severity == "warn"
