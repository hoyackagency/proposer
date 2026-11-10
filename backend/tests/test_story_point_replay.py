import json
from decimal import Decimal

import pytest

from app.estimation.trace import reconcile
from app.models.estimation_evidence import EngineRunTrace
from app.services.engine_runs import service as engine_service
from app.services.estimation_evidence import comparisons
from app.services.estimation_evidence.comparisons import ComparisonInput
from app.services.estimation_evidence.replay import replay_run, verify_run
from app.services.planning_documents import service as planning_service
from tests.engine_run_fixtures import synthetic_input
from tests.test_mixed_ai import ai_input, application, target
from tests.test_mixed_pipeline import db, mixed_input  # noqa: F401
from tests.test_phase3_replay import phase3_input
from tests.test_story_point_engine import jira_plan, persist_jira_version, story_input


def test_story_point_trace_and_replay_reproduce_client_blocks_and_hashes(db) -> None:  # noqa: F811
    session, proposal = db
    proposal.bidding_methodology = "story_points"
    proposal.max_block_hours = 100
    session.add(proposal)
    session.commit()
    version = persist_jira_version(proposal, jira_plan())

    run = planning_service.create_run_from_jira(session, proposal.id, version.document_id, version.id)

    assert run.status == "complete", run.reason
    assert verify_run(run).status == "intact"
    assert run.inputs["delivery_blocks"] == run.outputs["client"]["delivery_blocks"]
    trace = session.get(EngineRunTrace, run.id)
    assert trace is not None and trace.node_count > 0
    assert reconcile(json.loads(trace.nodes_json), run.outputs) == []
    replayed = replay_run(session, proposal.id, run.id)
    assert replayed.status == "reproduced"
    assert replayed.recorded_sha256 == replayed.replayed_sha256 == run.outputs_sha256


@pytest.mark.parametrize("phase", ["phase1", "phase2", "phase3"])
def test_phase_1_through_3_input_serialization_and_replay_hashes_are_unchanged(db, phase: str) -> None:  # noqa: F811
    session, proposal = db
    inputs = {"phase1": synthetic_input, "phase2": mixed_input, "phase3": phase3_input}[phase]()
    serialized = inputs.model_dump(mode="json")
    assert not {"bidding_methodology", "delivery_block_cap_hours", "delivery_blocks"} & set(serialized)

    run = engine_service.create_run(session, proposal.id, inputs)

    assert run.status == "complete", run.reason
    assert not {"bidding_methodology", "delivery_block_cap_hours", "delivery_blocks"} & set(run.inputs)
    replayed = replay_run(session, proposal.id, run.id)
    assert replayed.status == "reproduced"
    assert replayed.recorded_sha256 == replayed.replayed_sha256 == run.outputs_sha256


def assert_adjusted_blocks_match_final_packages(run) -> None:
    packages = {package["package_id"]: package for package in run.outputs["packages"]}
    for block in run.outputs["client"]["delivery_blocks"]:
        package = packages[block["package_id"]]
        assert Decimal(block["hours"]) == Decimal(package["base_hours"])
        assert Decimal(block["hours"]) == sum((Decimal(task["hours"]) for task in block["tasks"]), Decimal(0))
        for task, line in zip(block["tasks"], package["lines"], strict=True):
            assert Decimal(task["hours"]) == Decimal(line["hours"])


def test_non_unit_ai_adjustments_flow_to_client_blocks_and_replay(db) -> None:  # noqa: F811
    session, proposal = db
    proposal.bidding_methodology = "story_points"
    proposal.max_block_hours = 100
    session.add(proposal)
    session.commit()
    inputs = story_input().model_copy(update={"ai": ai_input([
        application([target("build", package_id="WP-001", r_id=None)], effect="0.5"),
        application([target("test", package_id="WP-001", r_id=None)], effect="2"),
    ])})

    run = engine_service.create_run(session, proposal.id, inputs)

    assert run.status == "complete", run.reason
    block = run.outputs["client"]["delivery_blocks"][0]
    assert Decimal(run.inputs["delivery_blocks"][0]["hours"]) == Decimal(60)
    assert Decimal(block["hours"]) == Decimal(90)
    assert [Decimal(task["hours"]) for task in block["tasks"]] == [Decimal(80), Decimal(10)]
    assert [task["story_points"] for task in block["tasks"]] == ["10", "5"]
    assert [task["hours_per_story_point"] for task in block["tasks"]] == ["4", "4"]
    assert_adjusted_blocks_match_final_packages(run)
    replayed = replay_run(session, proposal.id, run.id)
    assert replayed.status == "reproduced"
    assert replayed.replayed_sha256 == run.outputs_sha256


def test_package_multiplier_adjusts_client_tasks_blocks_and_archived_replay(db) -> None:  # noqa: F811
    session, proposal = db
    proposal.bidding_methodology = "story_points"
    proposal.max_block_hours = 100
    session.add(proposal)
    session.commit()
    base = engine_service.create_run(session, proposal.id, story_input())
    assert base.status == "complete", base.reason
    row = next(row for row in base.outputs["client"]["menu"] if row["priced"])

    comparison = comparisons.create_comparison(
        session,
        proposal.id,
        ComparisonInput(
            base_run_id=base.id,
            row_id=row["row_id"],
            driver={"kind": "package_hours_multiplier", "package_id": "WP-001", "multiplier": "1.25"},
        ),
    )

    scenario = session.get(type(base), comparison.scenario_run_id)
    assert scenario.status == "complete", scenario.reason
    block = scenario.outputs["client"]["delivery_blocks"][0]
    assert Decimal(block["hours"]) == Decimal(75)
    assert [Decimal(task["hours"]) for task in block["tasks"]] == [Decimal(50), Decimal(25)]
    assert [task["hours_per_story_point"] for task in block["tasks"]] == ["4", "4"]
    assert scenario.inputs["delivery_blocks"][0]["hours"] == "60"
    assert_adjusted_blocks_match_final_packages(scenario)
    replayed = replay_run(session, proposal.id, scenario.id)
    assert replayed.status == "reproduced"
    assert replayed.replayed_sha256 == scenario.outputs_sha256
