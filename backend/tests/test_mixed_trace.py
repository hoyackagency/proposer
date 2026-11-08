# backend/tests/test_mixed_trace.py
"""Calculation trace and reconciliation for mixed runs (BOE-05, Phase 2): the SFP package's sub-trace reads the
normalized benchmark rate, package lines carry their basis as evidence, and the run-level lines, totals and roles
reconcile with the outputs. The legacy trace is unchanged."""
from decimal import Decimal as D
from pathlib import Path

from app.estimation.canonical import canonical_json
from app.estimation.methods.packages import WorkPackageInput
from app.estimation.methods.trace_mixed import build_mixed_trace, reconcile_mixed
from app.estimation.registry import registry
from app.estimation.trace import reconcile
from app.models.engine_run import EngineRun
from app.services.engine_runs import service
from app.services.engine_runs.pipeline import run_engines
from app.services.estimation_evidence.findings import evidence_findings
from tests.engine_run_fixtures import synthetic_input
from tests.test_mixed_estimate import case, delivery_package, security_package, sfp_package
from tests.test_mixed_pipeline import db, mixed_input  # noqa: F401  (fixture)

TRACE_FIXTURE = Path(__file__).parent / "fixtures" / "estimation" / "synthetic_trace.json"


def by_id(nodes) -> dict:
    return {(n["node_id"] if isinstance(n, dict) else n.node_id): n for n in nodes}


def mixed_trace(packages=None):
    mixed, data, _ = case(packages)
    classes = {c.item_id: c for c in data.classifications[0]}
    return build_mixed_trace(mixed, registry(), classes, "apd", "majority"), mixed


def test_legacy_trace_unchanged():
    result = run_engines(synthetic_input())
    assert canonical_json(result.trace) == TRACE_FIXTURE.read_text(encoding="utf-8")


def test_mixed_run_carries_a_trace():
    result = run_engines(mixed_input())
    assert result.status == "complete" and result.trace and result.trace_error is None
    nodes = by_id(result.trace)
    assert "pkg.WP-001.pdr.selected" not in nodes and "pdr.selected" not in nodes
    level1 = [n for k, n in nodes.items() if k.startswith("pkg.WP-001.effort.item.") and k.endswith(".level1")]
    assert level1 and all(n["inputs"][1]["from_node"] == "benchmark.rate_per_sfp" for n in level1)
    for absent in ("pkg.WP-001.effort.base_total", "pkg.WP-001.effort.total.P70", "pkg.WP-001.uncertainty.multiplier.P70"):
        assert absent not in nodes
    assert "pkg.WP-001.roles.senior" in nodes and "pkg.WP-001.effort.requirement.R-001.base" in nodes


def test_mixed_trace_reconciles():
    result = run_engines(mixed_input())
    assert reconcile_mixed(result.trace, result.outputs) == []
    assert reconcile(result.trace, result.outputs) == []  # the dispatcher sends a mixed run to reconcile_mixed
    nodes, mixed = mixed_trace()
    found = by_id(nodes)
    assert D(found["effort.base_total"].output.value) == mixed.base
    assert D(found["effort.total.P70"].display.value) == mixed.displayed[70].total
    assert D(found["benchmark.rate_per_sfp"].output.value) == mixed.sfp.pdr.p50


def test_tampered_line_detected():
    result = run_engines(mixed_input())
    broken = [dict(n) for n in result.trace]
    for n in broken:
        if n["node_id"] == "effort.line.WP-002.P70":
            n["output"] = {**n["output"], "value": str(D(n["output"]["value"]) + 1)}
    problems = reconcile(broken, result.outputs)
    assert any(p.startswith("effort.total.P70: sum of effort.line.*.P70") for p in problems), problems



def _tamper(trace, node_id):
    broken = [dict(n) for n in trace]
    hit = [n for n in broken if n["node_id"] == node_id]
    assert len(hit) == 1, node_id
    hit[0]["output"] = {**hit[0]["output"], "value": str(D(hit[0]["output"]["value"]) + 1)}
    return broken


def test_tampered_total_detected():
    result = run_engines(mixed_input())
    problems = reconcile(_tamper(result.trace, "effort.total.P70"), result.outputs)
    assert any(p.startswith("effort.total.P70: sum of effort.line.*.P70") for p in problems), problems


def test_tampered_line_base_detected():
    result = run_engines(mixed_input())
    problems = reconcile(_tamper(result.trace, "effort.line.WP-003.base"), result.outputs)
    assert any(p.startswith("effort.base_total: sum of effort.line.*.base") for p in problems), problems


def test_tampered_role_detected():
    result = run_engines(mixed_input())
    problems = reconcile(_tamper(result.trace, "roles.devops"), result.outputs)
    assert any(p.startswith("effort.base_total: sum of roles.*") for p in problems), problems

def test_tampered_display_detected():
    result = run_engines(mixed_input())
    broken = [dict(n) for n in result.trace]
    for n in broken:
        if n["node_id"] == "effort.line.R-001.P70":
            n["display"] = {**n["display"], "value": str(D(n["display"]["value"]) + 1)}
    assert any("display" in p for p in reconcile_mixed(broken, result.outputs))


def test_normalization_node_is_judgment():
    nodes, mixed = mixed_trace()
    found = by_id(nodes)
    norm = found["benchmark.normalization"]
    assert norm.formula_id == "unit_conversion.factor.v1" and norm.evidence_status == "judgment"
    assert norm.output.unit == "ufp"
    assert [(i.name, i.unit) for i in norm.inputs] == [("size", "sfp"), ("factor", "ratio")]
    assert norm.inputs[0].from_node == "pkg.WP-001.size.total" and norm.inputs[1].constant_id == "sfp.ufp_factor"
    rate = found["benchmark.rate_per_sfp"]
    assert rate.formula_id == "unit_conversion.rate_per_size.v1" and rate.evidence_status == "judgment"
    assert rate.inputs[0].unit == "person_hour_per_ufp" and rate.output.unit == "person_hour_per_sfp"
    level1 = next(n for k, n in found.items() if k.startswith("pkg.WP-001.effort.item.") and k.endswith(".level1"))
    assert level1.evidence_status == "judgment"  # the conversion's judgment reaches every SFP item


def test_bottom_up_line_evidence_from_basis():
    measured = delivery_package()
    measured = measured.model_copy(update={"lines": [
        measured.lines[0].model_copy(update={"basis": measured.lines[0].basis.model_copy(update={"status": "measured"})}),
        *measured.lines[1:]]})
    nodes, _ = mixed_trace([sfp_package(), measured, security_package()])
    found = by_id(nodes)
    line0 = found["package.WP-002.line.0"]
    assert line0.formula_id == "bottom_up.quantity_times_rate.v1" and line0.evidence_status == "measured"
    assert [(i.name, i.assertion_id) for i in line0.inputs] == [
        ("quantity", "package.WP-002.line.0.quantity"), ("hours_per_unit", "package.WP-002.line.0.rate")]
    assert D(line0.output.value) == D(16)
    assert found["package.WP-002.line.1"].evidence_status == "judgment"
    base = found["package.WP-002.base"]
    assert base.formula_id == "sum.v1" and D(base.output.value) == D(40) and base.evidence_status == "judgment"
    assert [i.from_node for i in found["effort.line.WP-002.base"].inputs] == ["package.WP-002.base"]


def test_analogy_comparable_nodes():
    data = {**delivery_package().model_dump(), "method": "analogy", "lines": [], "role_split": {"devops": D(1)},
            "comparables": [
                {"project_ref": "ACME-1", "version": "v2", "actual_hours": D(50), "actuals_status": "reviewed",
                 "scope_note": "same pipeline", "adjustments": [
                     {"description": "one fewer environment", "delta_hours": D(-8),
                      "basis": {"status": "inferred", "note": "one environment"}}]},
                {"project_ref": "ACME-2", "version": "v1", "actual_hours": D(30), "actuals_status": "unreviewed",
                 "scope_note": "similar"}]}
    analogy = WorkPackageInput.model_validate(data)
    nodes, mixed = mixed_trace([sfp_package(), analogy, security_package()])
    found = by_id(nodes)
    c0, c1 = found["package.WP-002.comparable.0"], found["package.WP-002.comparable.1"]
    assert c0.formula_id == "analogy.actual_plus_adjustments.v1" and D(c0.output.value) == D(42)
    assert [i.assertion_id for i in c0.inputs] == ["package.WP-002.comparable.0.actual",
                                                   "package.WP-002.comparable.0.adjustment.0"]
    assert c0.evidence_status == "inferred" and c1.evidence_status == "inferred"  # unreviewed actuals are inferred
    base = found["package.WP-002.base"]
    assert base.formula_id == "analogy.mean_adjusted.v1" and D(base.output.value) == D(36)
    assert D(found["package.WP-002.roles.devops"].output.value) == D(36)
    assert reconcile_mixed(nodes, {"estimate": {"base_hours": str(mixed.base)}}) == []


def test_package_cv_policy_input_present():
    nodes, _ = mixed_trace()
    found = by_id(nodes)
    line = found["effort.line.WP-002.P70"]
    assert line.formula_id == "allocation.cv_weighted.v1"
    policy = [i for i in line.inputs if i.assertion_id == "policy.package_cv_class"]
    assert len(policy) == 1 and policy[0].unit == "policy" and line.evidence_status == "judgment"
    assert not [i for i in found["effort.line.R-001.P70"].inputs if i.assertion_id == "policy.package_cv_class"]


def test_judgment_package_propagates_judgment_to_totals():
    nodes, _ = mixed_trace()
    found = by_id(nodes)
    base = found["package.WP-003.base"]
    assert base.formula_id == "judgment.likely.v1" and base.evidence_status == "judgment"
    assert base.inputs[0].assertion_id == "package.WP-003.judgment.likely"
    assert found["effort.line.WP-003.base"].evidence_status == "judgment"
    assert found["effort.base_total"].evidence_status == "judgment"
    assert found["effort.total.P70"].evidence_status == "judgment"


def test_roles_sum_package_role_nodes():
    nodes, mixed = mixed_trace()
    found = by_id(nodes)
    senior = found["roles.senior"]
    assert senior.formula_id == "sum.v1"
    assert {i.from_node for i in senior.inputs} == {"pkg.WP-001.roles.senior", "package.WP-003.roles.senior"}
    assert D(senior.output.value) == mixed.role_hours["senior"]


def test_stopped_mixed_run_explains_missing_trace():
    duplicate = security_package(package_id="WP-004")
    result = run_engines(mixed_input([sfp_package(), delivery_package(), security_package(), duplicate]))
    assert result.status == "needs_review" and result.trace is None
    assert result.trace_error == "the run stopped before the estimate"


def test_offer_findings_clean_on_mixed_run(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_input())
    assert run.status == "complete"
    findings = evidence_findings(session, session.get(EngineRun, run.id))
    assert not [f for f in findings if f.code.startswith("trace_") and f.severity in ("block", "warn")], findings

