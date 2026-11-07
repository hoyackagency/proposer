"""One in-flight check for every LLM job a gateway restart would cut (I4): one test per source."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.models import Client
from app.models.adversarial import ReviewAnswerPass, ReviewPanel, ReviewRound
from app.models.agent_run import AgentRun
from app.models.proposal import Proposal
from app.models.visual import ProposalVisualJudgement, ProposalVisualRequest
from app.services.llm_in_flight import busy_message, in_flight


@pytest.fixture
def proposal(db_session):
    client = Client(company_name="Acme")
    db_session.add(client)
    db_session.commit()
    item = Proposal(client_id=client.id, title="Acme portal")
    db_session.add(item)
    db_session.commit()
    return item


def _panel(session, proposal, status="running", cancel_requested=False):
    panel = ReviewPanel(proposal_id=proposal.id, base_run_id=uuid4(), status=status, config_json="{}",
                        request_json="{}", baseline_hash="h", cancel_requested=cancel_requested)
    session.add(panel)
    session.commit()
    return panel


def _add(session, row):
    session.add(row)
    session.commit()
    return row


def test_nothing_running_is_an_empty_list(db_session, proposal):
    _panel(db_session, proposal, status="completed")
    _add(db_session, AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="completed"))
    assert in_flight(db_session) == []


@pytest.mark.parametrize("status", ["queued", "running", "revising", "redrafting"])
def test_a_review_panel_in_any_active_status_counts(db_session, proposal, status):
    panel = _panel(db_session, proposal, status=status)
    assert in_flight(db_session) == [f"review panel {panel.id} (proposal Acme portal) is {status}"]


def test_a_panel_whose_cancel_was_requested_still_counts(db_session, proposal):
    panel = _panel(db_session, proposal, status="revising", cancel_requested=True)
    assert in_flight(db_session) == [f"review panel {panel.id} (proposal Acme portal) is revising, cancel requested"]


@pytest.mark.parametrize("status", ["queued", "running"])
def test_an_answer_pass_queued_or_running_counts(db_session, proposal, status):
    panel = _panel(db_session, proposal, status="completed")
    round_ = _add(db_session, ReviewRound(panel_id=panel.id, number=1, revision_id="r", packet_json="{}",
                                          packet_hash="p", content_hash="c", draft_json="{}", expected_jobs=0))
    item = _add(db_session, ReviewAnswerPass(panel_id=panel.id, round_id=round_.id, proposal_id=proposal.id,
                                             base_run_id=uuid4(), status=status, answers_json="{}"))
    assert in_flight(db_session) == [f"answer pass {item.id} (proposal Acme portal) is {status}"]


@pytest.mark.parametrize("status", ["queued", "running"])
def test_a_layout_editor_job_queued_or_running_counts(db_session, proposal, status):
    run = _add(db_session, AgentRun(proposal_id=proposal.id, agent_name="layout_editor", status=status))
    _add(db_session, AgentRun(proposal_id=proposal.id, agent_name="layout_editor", status="completed"))
    assert in_flight(db_session) == [f"layout editor job {run.id} (proposal Acme portal) is {status}"]


@pytest.mark.parametrize("status", ["queued", "writing"])
def test_an_art_direction_request_in_progress_counts(db_session, proposal, status):
    item = _add(db_session, ProposalVisualRequest(proposal_id=proposal.id, status=status))
    _add(db_session, ProposalVisualRequest(proposal_id=proposal.id, status="done"))
    assert in_flight(db_session) == [f"art direction request {item.id} (proposal Acme portal) is {status}"]


@pytest.mark.parametrize("status", ["pending", "running"])
def test_a_cover_judge_batch_in_progress_counts(db_session, proposal, status):
    item = _add(db_session, ProposalVisualJudgement(proposal_id=proposal.id, slot="cover", batch_id=uuid4(),
                                                    status=status))
    _add(db_session, ProposalVisualJudgement(proposal_id=proposal.id, slot="cover", batch_id=uuid4(), status="picked"))
    assert in_flight(db_session) == [f"cover judge {item.id} (proposal Acme portal) is {status}"]


def test_a_writer_draft_in_progress_counts(db_session, proposal):
    run = _add(db_session, AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="running"))
    assert in_flight(db_session) == [f"writer draft {run.id} (proposal Acme portal) is running"]


def test_a_gov_write_in_progress_counts(db_session, proposal):
    proposal.proposal_template = "gov"
    _add(db_session, proposal)
    run = _add(db_session, AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="running"))
    assert in_flight(db_session) == [f"gov write {run.id} (proposal Acme portal) is running"]


def test_a_planning_writer_run_in_progress_counts(db_session, proposal):
    run = _add(db_session, AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="running",
                                    input_json=json.dumps({"engagement_kind": "audit"})))
    assert in_flight(db_session) == [f"planning writer run {run.id} (proposal Acme portal) is running"]


def test_descriptions_carry_no_prompt_text(db_session, proposal):
    _add(db_session, AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="running",
                              input_json=json.dumps({"prompt": "SECRET PROMPT TEXT"})))
    assert "SECRET" not in " ".join(in_flight(db_session))


# --- the routes --------------------------------------------------------------------------------------------------


BODY = {"profiles": ["proposal-writer"], "model": "grok-4.6", "provider": "xai-oauth",
        "base_url": "https://api.x.ai/v1", "reasoning_effort": "high"}


@pytest.fixture
def api(db_session):
    from app.api.deps import get_session
    from app.main import app

    app.dependency_overrides[get_session] = lambda: db_session
    yield TestClient(app)
    app.dependency_overrides.pop(get_session, None)


def test_the_in_flight_route_lists_the_jobs(api, db_session, proposal):
    assert api.get("/api/v1/llm/in-flight").json() == {"in_flight": []}
    panel = _panel(db_session, proposal, status="queued", cancel_requested=True)
    assert api.get("/api/v1/llm/in-flight").json() == {
        "in_flight": [f"review panel {panel.id} (proposal Acme portal) is queued, cancel requested"]}


def test_submit_is_409_with_the_joined_list_while_work_is_in_flight(api, db_session, proposal):
    layout = _add(db_session, AgentRun(proposal_id=proposal.id, agent_name="layout_editor", status="queued"))
    art = _add(db_session, ProposalVisualRequest(proposal_id=proposal.id, status="writing"))
    response = api.post("/api/v1/llm/model-rotation", json=BODY)
    assert response.status_code == 409
    assert response.json()["detail"] == busy_message([
        f"layout editor job {layout.id} (proposal Acme portal) is queued",
        f"art direction request {art.id} (proposal Acme portal) is writing",
    ])
