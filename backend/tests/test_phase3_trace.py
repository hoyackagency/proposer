"""Phase 3 AI/risk lineage and Phase 2/3 leaf reconciliation."""
import json
from decimal import Decimal as D

import pytest

from app.estimation.ai.schemas import AiTarget
from app.estimation.canonical import sha256_of
from app.estimation.trace import reconcile
from app.services.engine_runs.pipeline import run_engines
from tests.engine_run_fixtures import synthetic_input
from tests.fixtures.estimation.pilots import tiny_integration
from tests.test_mixed_ai import ai_input, application, target
from tests.test_mixed_estimate import functional_bottom_up
from tests.test_mixed_pipeline import mixed_input
from tests.test_mixed_risk import risk_model


def by_id(result):
    return {node["node_id"]: node for node in result.trace}


def tamper(result, node_id, *, display=False):
    broken = json.loads(json.dumps(result.trace))
    node = next(node for node in broken if node["node_id"] == node_id)
    key = "display" if display else "output"
    node[key]["value"] = str(D(node[key]["value"]) + 1)
    return broken


def phase3_data(trials=100):
    ai = ai_input([application([
        target("build"),
        AiTarget(package_id="WP-002", coverage_key="delivery.environments"),
    ])])
    return mixed_input().model_copy(update={"ai": ai, "risk_model": risk_model(trials)})


@pytest.fixture(scope="module")
def phase3():
    result = run_engines(phase3_data())
    assert result.status == "complete", result.reason
    assert result.trace_error is None
    return result


@pytest.mark.parametrize("name,data,nodes,digest", [
    ("legacy", synthetic_input(), 417, "b9fd97543ee36f711d63ee7cbc41b2a99a893cb18c4921dd8c7019d7d8b8ba16"),
    ("phase2", mixed_input(), 348, "595e2b2a9b87f62bfbe9e3e5309167cf54dd31da7e2184a888fd1ccd60051b61"),
])
def test_existing_traces_remain_byte_identical(name, data, nodes, digest):
    result = run_engines(data)
    assert result.status == "complete", name
    assert len(result.trace) == nodes
    assert sha256_of(result.trace) == digest
    assert reconcile(result.trace, result.outputs) == []


def test_phase3_trace_has_ai_and_monte_carlo_formulas_without_trial_nodes(phase3):
    nodes = by_id(phase3)
    sfp = next(node for node_id, node in nodes.items() if node_id.endswith(".build.adjusted"))
    bottom_up = nodes["package.WP-002.line.0.ai"]
    assert sfp["formula_id"] == "eligible_hours.divide_throughput_multiplier.v1"
    assert bottom_up["formula_id"] == "eligible_hours.divide_throughput_multiplier.v1"
    assert nodes["package.WP-002.line.0.ai_reduction"]["formula_id"] == "ai.reduction.baseline_minus_adjusted.v1"
    assert nodes["risk.simulation"]["formula_id"] == "monte_carlo.splitmix64_acklam.summary.v1"
    assert nodes["risk.quantile.P70"]["formula_id"] == "simulation.quantile.sorted_linear.v1"
    assert nodes["risk.allocation.WP-002"]["formula_id"] == "simulation.variance_contribution.v1"
    assert nodes["effort.total.P70"]["formula_id"] == "simulation.aggregate_quantile.v1"
    assert "uncertainty.multiplier.P70" not in nodes
    assert not [node_id for node_id in nodes if ".trial" in node_id]
    serialized = json.dumps(phase3.outputs)
    assert "line_samples" not in serialized and "total_samples" not in serialized
    assert reconcile(phase3.trace, phase3.outputs) == []


def test_time_ratio_ai_formula_reconciles():
    data = tiny_integration().model_copy(update={
        "packages": [functional_bottom_up()],
        "ai": ai_input([application(
            [target("build", r_id=None)], assumption_id="metr2025.task_time",
            parameter_type="time_ratio", effect="1.19",
        )]),
    })
    result = run_engines(data)
    assert result.status == "complete", result.reason
    node = by_id(result)["package.WP-001.line.0.ai"]
    assert node["formula_id"] == "eligible_hours.multiply_time_ratio.v1"
    assert reconcile(result.trace, result.outputs) == []


@pytest.mark.parametrize("node_id", [
    "package.WP-002.line.0",
    "package.WP-002.base",
    "pkg.WP-001.roles.senior",
])
def test_phase2_bottom_up_package_and_role_leaf_tampering_is_detected(node_id):
    result = run_engines(mixed_input())
    problems = reconcile(tamper(result, node_id), result.outputs)
    assert any(node_id in problem for problem in problems), problems


def test_phase2_sfp_activity_leaf_tampering_is_detected():
    result = run_engines(mixed_input())
    node_id = next(node["node_id"] for node in result.trace
                   if node["node_id"].startswith("pkg.WP-001.effort.item.")
                   and node["node_id"].endswith(".build"))
    problems = reconcile(tamper(result, node_id), result.outputs)
    assert any(node_id in problem for problem in problems), problems


@pytest.mark.parametrize("node_id", [
    "package.WP-002.line.0.ai",
    "package.WP-002.line.0.ai_reduction",
    "risk.quantile.P70",
    "risk.allocation.WP-002",
    "effort.total.P70",
    "roles.senior",
])
def test_phase3_ai_risk_aggregate_and_role_tampering_is_detected(phase3, node_id):
    problems = reconcile(tamper(phase3, node_id), phase3.outputs)
    assert problems, node_id


def test_phase3_sfp_ai_leaf_tampering_is_detected(phase3):
    node_id = next(node_id for node_id in by_id(phase3) if node_id.endswith(".build.adjusted"))
    problems = reconcile(tamper(phase3, node_id), phase3.outputs)
    assert any(node_id in problem for problem in problems), problems


def test_phase3_display_tampering_is_detected(phase3):
    problems = reconcile(tamper(phase3, "effort.line.WP-002.P70", display=True), phase3.outputs)
    assert any("display" in problem for problem in problems), problems


def test_scenario_only_and_weakest_evidence_reach_derived_nodes(phase3):
    nodes = by_id(phase3)
    ai_nodes = [node for node_id, node in nodes.items()
                if node_id.endswith(".adjusted") or node_id.endswith(".ai")]
    assert ai_nodes
    for node in ai_nodes:
        assert node["use_status"] == "scenario_only"
        assert node["evidence_status"] == "judgment"
        assert node["calibration_status"] == "not_validated"
    for node_id in ("effort.base_total", "effort.total.P70", "effort.line.WP-002.P70", "roles.engineer_qa"):
        assert nodes[node_id]["use_status"] == "scenario_only"
    assert phase3.outputs["estimate"]["use_status"] == "scenario_only"


def test_failed_convergence_propagates_scenario_only_through_risk_and_effort():
    result = run_engines(mixed_input().model_copy(update={"risk_model": risk_model(10)}))
    assert result.status == "complete", result.reason
    assert result.outputs["risk"]["converged"] is False
    nodes = by_id(result)
    for node_id in ("risk.simulation", "risk.quantile.P70", "risk.convergence.P70",
                    "effort.total.P70", "effort.line.WP-002.P70"):
        assert nodes[node_id]["use_status"] == "scenario_only"
    assert nodes["roles.senior"]["use_status"] == "committed"  # base roles do not depend on simulated allowances
    assert reconcile(result.trace, result.outputs) == []


def test_shared_driver_event_and_allowance_model_recomputes_exactly():
    from app.estimation.risk.schemas import SharedDriver
    from tests.test_risk_simulation import allowance, event

    model = risk_model(100)
    packages = list(model.packages)
    packages[0] = packages[0].model_copy(update={"driver_id": "market", "loading": D("0.8")})
    packages[1] = packages[1].model_copy(update={"driver_id": "market", "loading": D("0.4")})
    model = model.model_copy(update={
        "packages": packages,
        "drivers": [SharedDriver(driver_id="market", title="Shared market")],
        "events": [event()],
        "allowances": [allowance()],
    })
    result = run_engines(mixed_input().model_copy(update={"risk_model": model}))
    assert result.status == "complete", result.reason
    assert result.outputs["risk"]["model"]["events"] and result.outputs["risk"]["model"]["allowances"]
    assert reconcile(result.trace, result.outputs) == []


@pytest.mark.parametrize("node_id,input_name,value", [
    ("risk.package.WP-001.distribution", "p90", "1.5"),
    ("risk.quantile.P70", "percentile", "50"),
    ("risk.simulation", "algorithm", "tampered-algorithm"),
])
def test_risk_trace_parameter_and_policy_tampering_is_detected(phase3, node_id, input_name, value):
    broken = json.loads(json.dumps(phase3.trace))
    node = next(node for node in broken if node["node_id"] == node_id)
    item = next(item for item in node["inputs"] if item["name"] == input_name)
    item["value"] = value
    problems = reconcile(broken, phase3.outputs)
    assert any(node_id in problem for problem in problems), problems


def test_risk_output_distribution_tampering_changes_recomputed_summary(phase3):
    outputs = json.loads(json.dumps(phase3.outputs))
    outputs["risk"]["model"]["packages"][0]["p90"] = "1.5"
    problems = reconcile(phase3.trace, outputs)
    assert any("risk.package.WP-001.distribution" in problem for problem in problems), problems
    assert any("deterministic simulation" in problem for problem in problems), problems


def test_all_p70_batch_quantile_tampering_is_detected(phase3):
    outputs = json.loads(json.dumps(phase3.outputs))
    batch = outputs["risk"]["convergence"]["batches"]["P70"]
    batch["batch_quantiles"] = [str(D(value) + 1) for value in batch["batch_quantiles"]]
    problems = reconcile(phase3.trace, outputs)
    assert any("P70.batch_quantiles" in problem and "deterministic simulation" in problem
               for problem in problems), problems


@pytest.mark.parametrize("kind", ["phase2", "phase3"])
def test_strengthened_total_evidence_is_detected(phase3, kind):
    result = run_engines(mixed_input()) if kind == "phase2" else phase3
    broken = json.loads(json.dumps(result.trace))
    node = next(node for node in broken if node["node_id"] == "effort.total.P70")
    assert node["evidence_status"] == "judgment"
    node["evidence_status"] = "measured"
    problems = reconcile(broken, result.outputs)
    assert any("effort.total.P70: evidence measured" in problem for problem in problems), problems


@pytest.mark.parametrize("kind", ["phase2", "phase3"])
@pytest.mark.parametrize("leaf", ["size_item", "size_total", "level1", "activity"])
def test_sfp_size_level1_and_activity_arithmetic_tampering_is_detected(phase3, kind, leaf):
    result = run_engines(mixed_input()) if kind == "phase2" else phase3

    def match(node_id):
        if leaf == "size_item":
            return node_id.startswith("pkg.WP-001.size.item.")
        if leaf == "size_total":
            return node_id == "pkg.WP-001.size.total"
        if leaf == "level1":
            return node_id.startswith("pkg.WP-001.effort.item.") and node_id.endswith(".level1")
        return (node_id.startswith("pkg.WP-001.effort.item.") and node_id.endswith(".design")
                and ".ai.item." not in node_id)

    node_id = next(node["node_id"] for node in result.trace if match(node["node_id"]))
    problems = reconcile(tamper(result, node_id), result.outputs)
    assert any(node_id in problem and "leaf arithmetic" in problem for problem in problems), problems


@pytest.mark.parametrize("field", ["baseline", "resultant", "adjustment", "savings", "added"])
def test_contradictory_ai_output_identities_are_detected(phase3, field):
    outputs = json.loads(json.dumps(phase3.outputs))
    detail = outputs["ai"]["adjustments"][0]
    detail[field] = str(D(detail[field]) + 1)
    problems = reconcile(phase3.trace, outputs)
    assert any(f"outputs AI {field}" in problem or "savings/adjustment" in problem for problem in problems), problems


def test_ai_assumption_parameter_metadata_tampering_is_detected(phase3):
    broken = json.loads(json.dumps(phase3.trace))
    node = next(node for node in broken if node["node_id"] == "package.WP-002.line.0.ai")
    node["note"] = node["note"].replace("hypothesis.2x", "hypothesis.5x")
    parameter = next(item for item in node["inputs"] if item["name"] == "throughput_multiplier")
    parameter["value"] = "4"
    problems = reconcile(broken, phase3.outputs)
    assert any("assumption/version/metric" in problem for problem in problems), problems
    assert any("parameter/effect" in problem for problem in problems), problems


def test_bottom_up_unadjusted_minus_signed_reduction_is_checked(phase3):
    problems = reconcile(tamper(phase3, "package.WP-002.line.0"), phase3.outputs)
    assert any("package.WP-002.line.0: leaf arithmetic" in problem for problem in problems), problems
