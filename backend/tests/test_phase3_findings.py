"""Phase 3 findings, observe-mode offer behavior and catalog read routes."""
from copy import deepcopy
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.estimation.ai.schemas import AiApplicability, AiTarget
from app.estimation.compute.schemas import ComputeBudget, ComputeUsage
from app.estimation.risk.schemas import RiskAllocation, ScenarioAllowance
from app.models.engine_run import EngineRun
from app.services.engine_pricing import ConflictError
from app.services.engine_runs import service
from app.services.engine_runs.schemas import EngineRunInput
from app.services.estimation_evidence.comparisons import ComparisonInput, create_comparison
from app.services.estimation_evidence.findings import _phase3_findings, evidence_findings
from tests.test_engine_run_routes import api  # noqa: F401
from tests.test_estimate_comparisons import _risk_with_event
from tests.test_mixed_ai import ai_input, application, target
from tests.test_mixed_pipeline import db, mixed_input  # noqa: F401
from tests.test_mixed_risk import risk_model


def _codes(session, run):
    return {finding.code: finding for finding in evidence_findings(session, run)}


def _bottom_up_ai(status="reviewed_scenario"):
    return ai_input([application(
        [AiTarget(package_id="WP-002", coverage_key="delivery.environments")],
        applicability=AiApplicability(status=status, rationale="Synthetic applicability fixture"),
    )])


def _create(session, proposal, inputs):
    run = service.create_run(session, proposal.id, inputs)
    assert run.status == "complete", run.reason
    return run


def _row(run):
    return next(row["row_id"] for row in run.outputs["client"]["menu"] if row["priced"])


def test_unapproved_ai_warns_and_needs_the_existing_explicit_offer_exception(db):  # noqa: F811
    session, proposal = db
    run = _create(session, proposal, mixed_input().model_copy(update={"ai": _bottom_up_ai()}))
    found = _codes(session, run)
    assert found["ai_scenario_only"].severity == "warn"
    assert found["ai_scenario_only"].ids == ["hypothesis.2x"]
    assert "benchmark_ai_inclusion_unknown" not in found
    assert not [finding for finding in found.values() if finding.severity == "block"]

    service.adopt(session, proposal.id, run.id)
    row_id = _row(run)
    with pytest.raises(ValueError, match="needs owner review"):
        service.set_offer(session, proposal.id, run.id, row_id)
    offer = service.set_offer(
        session, proposal.id, run.id, row_id,
        exception_reason="Owner explicitly approved this disclosed AI scenario",
        channel="mcp",
    )
    assert offer["exception"]["reason"] == "Owner explicitly approved this disclosed AI scenario"
    assert _codes(session, run)["exception_by_agent"].severity == "warn"


def test_unknown_benchmark_ai_inclusion_warns_without_a_new_offer_block(db):  # noqa: F811
    session, proposal = db
    run = _create(session, proposal, mixed_input().model_copy(update={
        "ai": ai_input([application([target("build")])]),
    }))
    found = _codes(session, run)
    assert found["benchmark_ai_inclusion_unknown"].severity == "warn"
    assert found["ai_scenario_only"].severity == "warn"
    assert not [finding for finding in found.values() if finding.severity == "block"]


def test_oversight_dispositions_are_visible_informational_findings(db):  # noqa: F811
    session, proposal = db
    run = _create(session, proposal, mixed_input().model_copy(update={"ai": _bottom_up_ai()}))
    inputs = EngineRunInput.model_validate_json(run.inputs_json)
    found = {finding.code: finding for finding in _phase3_findings(inputs, run.outputs)}
    assert found["ai_oversight_not_applicable"].severity == "info"
    assert len(found["ai_oversight_not_applicable"].ids) == 3

    app = inputs.ai.applications[0]
    oversight = []
    for index, entry in enumerate(app.oversight):
        disposition = "source_included" if index == 0 else "package" if index == 1 else "not_applicable"
        oversight.append(entry.model_copy(update={
            "disposition": disposition,
            "package_id": "WP-003" if disposition == "package" else None,
        }))
    inputs.ai = inputs.ai.model_copy(update={
        "applications": [app.model_copy(update={"oversight": oversight})],
    })
    found = {finding.code: finding for finding in _phase3_findings(inputs, run.outputs)}
    assert found["ai_oversight_source_included"].severity == "info"
    assert found["ai_oversight_package"].severity == "info"
    assert found["ai_oversight_package"].ids == ["WP-003"]
    assert "ai_oversight_not_applicable" in found


def test_failed_simulation_convergence_warns_and_uses_owner_exception_not_a_block(db):  # noqa: F811
    session, proposal = db
    run = _create(session, proposal, mixed_input().model_copy(update={"risk_model": risk_model(trials=10)}))
    found = _codes(session, run)
    assert found["simulation_not_converged"].severity == "warn"
    assert not [finding for finding in found.values() if finding.severity == "block"]
    service.adopt(session, proposal.id, run.id)
    offer = service.set_offer(session, proposal.id, run.id, _row(run), exception_reason="Owner reviewed convergence")
    assert offer["exception"]["reason"] == "Owner reviewed convergence"


def test_duplicate_contingency_is_rejected_before_calculation():
    model = _risk_with_event()
    allowance = ScenarioAllowance(
        hours=D(4),
        allocations=[RiskAllocation(package_id="WP-001", share=D(1))],
        basis=model.events[0].impact_basis,
        risk_ids=["RSK-001"],
    )
    with pytest.raises(ValidationError, match="duplicate contingency"):
        model.model_copy(update={"allowances": [allowance]}).__class__.model_validate({
            **model.model_dump(mode="python"), "allowances": [allowance],
        })


def test_defensive_duplicate_contingency_finding_blocks_and_unknown_overlap_warns(db):  # noqa: F811
    session, proposal = db
    inputs = mixed_input().model_copy(update={"risk_model": _risk_with_event()})
    run = _create(session, proposal, inputs)
    outputs = deepcopy(run.outputs)
    outputs["risk"]["model"]["allowances"] = [{"risk_ids": ["RSK-001"]}]
    found = {finding.code: finding for finding in _phase3_findings(inputs, outputs)}
    assert found["duplicate_contingency"].severity == "block"
    assert found["duplicate_contingency"].ids == ["RSK-001"]

    outputs = deepcopy(run.outputs)
    outputs["risk"]["model"]["events"][0]["overlap"] = "unknown"
    found = {finding.code: finding for finding in _phase3_findings(inputs, outputs)}
    assert found["duplicate_contingency"].severity == "warn"
    assert found["duplicate_contingency"].ids == ["RSK-001"]


def test_unknown_compute_is_informational_and_does_not_block_a_valid_offer(db):  # noqa: F811
    session, proposal = db
    compute = [ComputeBudget(purpose="implementation", usage=[ComputeUsage(
        usage_id="implementation.tokens",
        kind="input_tokens",
        quantity=None,
        unit="million_tokens",
        basis="Synthetic unknown token forecast",
    )])]
    run = _create(session, proposal, mixed_input().model_copy(update={"compute": compute}))
    found = _codes(session, run)
    assert found["compute_not_calculated"].severity == "info"
    assert found["compute_not_calculated"].ids == ["implementation"]
    assert "quantity is unknown" in found["compute_not_calculated"].message
    assert not [finding for finding in found.values() if finding.severity == "block"]
    service.adopt(session, proposal.id, run.id)
    offer = service.set_offer(session, proposal.id, run.id, _row(run))
    assert offer["run_id"] == str(run.id) and "exception" not in offer


def test_sensitivity_scenario_only_finding_cannot_be_waived(db):  # noqa: F811
    session, proposal = db
    base = _create(session, proposal, mixed_input())
    row_id = _row(base)
    comparison = create_comparison(session, proposal.id, ComparisonInput(
        base_run_id=base.id, row_id=row_id, driver={"kind": "no_ai"},
    ))
    scenario = session.get(EngineRun, comparison.scenario_run_id)
    found = _codes(session, scenario)
    assert found["sensitivity_scenario_only"].severity == "info"
    with pytest.raises(ValueError, match="cannot be adopted or offered"):
        service.adopt(session, proposal.id, scenario.id)
    with pytest.raises(ConflictError, match="cannot be adopted or offered"):
        service.set_offer(
            session, proposal.id, scenario.id, row_id,
            exception_reason="An exception cannot waive sensitivity isolation",
        )


def test_catalog_read_routes_preserve_versions_decimals_and_source_limitations(api):  # noqa: F811
    http, _proposal = api
    assumptions = http.get("/api/v1/estimation/ai-assumptions")
    assert assumptions.status_code == 200, assumptions.text
    body = assumptions.json()
    assert body["version"] == "ai.v1"
    cui = next(item for item in body["assumptions"] if item["assumption_id"] == "cui2025.pooled_throughput")
    assert cui["effect"] == "1.2608"
    assert cui["original_metric"] == "completed pull requests per week"
    assert "not a direct measurement of person-hour savings" in cui["uncertainty"]
    assert cui["default_applicability"] == "unreviewed"

    prices = http.get("/api/v1/estimation/compute-prices")
    assert prices.status_code == 200, prices.text
    assert prices.json() == {"version": "compute-prices.v1", "prices": []}
