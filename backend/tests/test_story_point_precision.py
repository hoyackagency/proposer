from decimal import Decimal, localcontext

from app.estimation.canonical import sha256_of
from app.estimation.trace import reconcile
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import EngineRunInput
from app.services.planning_documents.service import engine_input_from_jira
from tests.test_mixed_ai import application, ai_input, target
from tests.test_mixed_estimate import delivery_package, security_package, sfp_package
from tests.test_mixed_pipeline import mixed_input
from tests.test_story_point_engine import jira_plan, reconcile_block_totals, reviewed_jira_version


def high_precision_nonstory_input() -> EngineRunInput:
    package = delivery_package()
    updates = [
        (Decimal("2.00000000000000000000000000000001"), Decimal("8.00000000000000000000000000000002")),
        (Decimal("1.00000000000000000000000000000001"), Decimal("16.00000000000000000000000000000002")),
        (Decimal("1.00000000000000000000000000000001"), Decimal("8.00000000000000000000000000000002")),
    ]
    lines = [
        line.model_copy(update={"quantity": quantity, "hours_per_unit": rate})
        for line, (quantity, rate) in zip(package.lines, updates, strict=True)
    ]
    package = package.model_copy(update={"lines": lines})
    return mixed_input([sfp_package(), package, security_package()])


def high_precision_story_input() -> EngineRunInput:
    content = jira_plan()
    precise = {
        0: ("10.00000000000000000000000000000001", "4"),
        1: ("5.00000000000000000000000000000001", "4"),
        2: ("10.00000000000000000000000000000001", "6.00000000000000000000000000000002"),
        3: ("5.00000000000000000000000000000001", "8"),
    }
    for index, (points, rate) in precise.items():
        content["tasks"][index]["story_points"] = points
        content["tasks"][index]["hours_per_story_point"] = rate
    reconcile_block_totals(content)
    proposal, version = reviewed_jira_version(content)
    return engine_input_from_jira(proposal, version)


def test_high_precision_nonstory_bottom_up_output_and_trace_match_prefix_bytes() -> None:
    with localcontext() as context:
        context.prec = 28
        result = run_engines(high_precision_nonstory_input())
        assert result.status == "complete", result.reason
        assert result.trace and result.trace_error is None
        assert reconcile(result.trace, result.outputs) == []

    assert sha256_of(result.outputs) == "a1dd2fdf5a49b6be02bdaed4fd8abecf600e8b0003763c21a1df0af87505c6f1"
    assert sha256_of(result.trace) == "f7421b0a1e3fa706083c767b5346b69e06198a79e34613b8f0e32621093d662e"
    package = next(entry for entry in result.outputs["packages"] if entry["package_id"] == "WP-002")
    assert [line["hours"] for line in package["lines"]] == [
        "16.00000000000000000000000000",
        "16.00000000000000000000000000",
        "8.000000000000000000000000000",
    ]
    assert package["base_hours"] == package["role_hours"]["devops"] == "40.00000000000000000000000000"


def test_high_precision_story_factor_one_ai_preserves_all_effort_totals_and_reconciles() -> None:
    baseline_input = high_precision_story_input()
    with localcontext() as context:
        context.prec = 20
        baseline = run_engines(baseline_input)
        assert baseline.status == "complete", baseline.reason

    data = baseline_input.model_dump(mode="json")
    data["ai"] = ai_input([
        application([target("build", package_id="WP-001", r_id=None)], effect="1"),
    ]).model_dump(mode="json")
    adjusted_input = EngineRunInput.model_validate(data)
    with localcontext() as context:
        context.prec = 20
        adjusted = run_engines(adjusted_input)
        assert adjusted.status == "complete", adjusted.reason
        assert adjusted.trace and adjusted.trace_error is None
        assert reconcile(adjusted.trace, adjusted.outputs) == []

    assert adjusted.outputs["client"]["delivery_blocks"] == baseline.outputs["client"]["delivery_blocks"]
    assert adjusted.outputs["estimate"]["base_hours"] == baseline.outputs["estimate"]["base_hours"]
    assert adjusted.outputs["estimate"]["role_hours"] == baseline.outputs["estimate"]["role_hours"]
    for before, after in zip(baseline.outputs["packages"], adjusted.outputs["packages"], strict=True):
        assert after["base_hours"] == before["base_hours"]
        assert after["role_hours"] == before["role_hours"]
        assert [line["hours"] for line in after["lines"]] == [line["hours"] for line in before["lines"]]

    detail = adjusted.outputs["ai"]["adjustments"][0]
    original_hours = baseline.outputs["packages"][0]["lines"][0]["hours"]
    assert detail["baseline_eligible"] == detail["adjusted_eligible"] == detail["resultant"] == original_hours
    assert detail["savings"] == detail["adjustment"] == detail["added"] == "0"
    nodes = {node["node_id"]: node["output"]["value"] for node in adjusted.trace}
    assert nodes["package.WP-001.line.0.unadjusted"] == original_hours
    assert nodes["package.WP-001.line.0.ai"] == original_hours
    assert nodes["package.WP-001.line.0"] == original_hours
