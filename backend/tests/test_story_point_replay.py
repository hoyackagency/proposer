import json

import pytest

from app.estimation.trace import reconcile
from app.models.estimation_evidence import EngineRunTrace
from app.services.engine_runs import service as engine_service
from app.services.estimation_evidence.replay import replay_run, verify_run
from app.services.planning_documents import service as planning_service
from tests.engine_run_fixtures import synthetic_input
from tests.test_mixed_pipeline import db, mixed_input  # noqa: F401
from tests.test_phase3_replay import phase3_input
from tests.test_story_point_engine import jira_plan, persist_jira_version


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
