"""Every piece of LLM work a gateway restart would cut, as plain descriptions (ids, titles and statuses only; never
prompt text or secrets).

A model rotation restarts the Hermes gateway, so it is refused while anything here is queued or running: at submit
(409), just before a direct apply, and on the host, which asks GET /api/v1/llm/in-flight before it restarts anything.
Each source is a job table with a persisted status:

- review panels (reviewpanel) in any ACTIVE status, including one whose cancel was requested but has not stopped;
- answer passes (reviewanswerpass) queued or running;
- layout-editor jobs (agentrun, agent_name layout_editor) queued or running;
- art direction (proposal_visual_request) queued or writing, and cover-judge batches (proposal_visual_judgement)
  pending or running;
- writer drafts, gov writes and planning-writer runs (agentrun, agent_name proposal_writer) running;
- background writes (write_job) queued or running: a queued write has no writer run yet but will call the model;
- model calls this API process has in progress (hermes_client.calls_in_progress): the in-request work that saves no
  row (section regeneration, gov section regeneration, cross-examination, pain chain), and every worker's calls too.
"""

from __future__ import annotations

import json

from sqlmodel import Session, select

from app.models.adversarial import ReviewAnswerPass, ReviewPanel
from app.models.agent_run import AgentRun
from app.models.proposal import Proposal
from app.models.visual import ProposalVisualJudgement, ProposalVisualRequest
from app.models.write_job import ACTIVE as WRITE_JOB_ACTIVE, WriteJob
from app.schemas.proposal_writer import PLANNING_ENGAGEMENT_KINDS
from app.services import hermes_client
from app.services.adversarial.service import ACTIVE as PANEL_ACTIVE
from app.services.layout.editor import AGENT_NAME as LAYOUT_AGENT
from app.services.visuals.service import ACTIVE as VISUAL_ACTIVE
from app.services.visuals.worker import OPEN_JUDGEMENT

BUSY_PREFIX = "Rotate the model after this finishes: "
ANSWER_PASS_ACTIVE = ("queued", "running")
LAYOUT_ACTIVE = ("queued", "running")
WRITER_ACTIVE = ("running",)


def in_flight(session: Session) -> list[str]:
    """One line per job, such as "review panel <id> (proposal <title>) is revising". Empty when nothing runs."""
    titles: dict = {}

    def title(proposal_id) -> str:
        if proposal_id not in titles:
            proposal = session.get(Proposal, proposal_id)
            titles[proposal_id] = proposal.title if proposal else "deleted"
        return titles[proposal_id]

    found: list[str] = []
    for panel in session.exec(select(ReviewPanel).where(ReviewPanel.status.in_(tuple(PANEL_ACTIVE)))
                              .order_by(ReviewPanel.created_at)):
        state = f"{panel.status}, cancel requested" if panel.cancel_requested else panel.status
        found.append(f"review panel {panel.id} (proposal {title(panel.proposal_id)}) is {state}")
    for item in session.exec(select(ReviewAnswerPass).where(ReviewAnswerPass.status.in_(ANSWER_PASS_ACTIVE))):
        found.append(f"answer pass {item.id} (proposal {title(item.proposal_id)}) is {item.status}")
    for run in session.exec(select(AgentRun).where(AgentRun.agent_name == LAYOUT_AGENT,
                                                    AgentRun.status.in_(LAYOUT_ACTIVE)).order_by(AgentRun.created_at)):
        found.append(f"layout editor job {run.id} (proposal {title(run.proposal_id)}) is {run.status}")
    for item in session.exec(select(ProposalVisualRequest).where(ProposalVisualRequest.status.in_(VISUAL_ACTIVE))
                             .order_by(ProposalVisualRequest.created_at)):
        found.append(f"art direction request {item.id} (proposal {title(item.proposal_id)}) is {item.status}")
    for item in session.exec(select(ProposalVisualJudgement).where(ProposalVisualJudgement.status.in_(OPEN_JUDGEMENT))
                             .order_by(ProposalVisualJudgement.created_at)):
        found.append(f"cover judge {item.id} (proposal {title(item.proposal_id)}) is {item.status}")
    for run in session.exec(select(AgentRun).where(AgentRun.agent_name == "proposal_writer",
                                                    AgentRun.status.in_(WRITER_ACTIVE)).order_by(AgentRun.created_at)):
        found.append(f"{_writer_kind(session, run)} {run.id} (proposal {title(run.proposal_id)}) is {run.status}")
    for job in session.exec(select(WriteJob).where(WriteJob.status.in_(WRITE_JOB_ACTIVE)).order_by(WriteJob.created_at)):
        found.append(f"write for {title(job.proposal_id)} ({job.status})")
    calls = hermes_client.calls_in_progress()
    if calls > 0:
        found.append(f"{calls} model call(s) in progress in the API")
    return found


def busy_message(items: list[str]) -> str:
    return BUSY_PREFIX + "; ".join(items)


def _writer_kind(session: Session, run: AgentRun) -> str:
    # The same dispatch the writer makes (proposal_writer_service._write_run): gov template first, then planning.
    proposal = session.get(Proposal, run.proposal_id)
    if proposal is not None and proposal.proposal_template == "gov":
        return "gov write"
    try:
        payload = json.loads(run.input_json or "{}")
    except ValueError:
        payload = {}
    if isinstance(payload, dict) and payload.get("engagement_kind") in PLANNING_ENGAGEMENT_KINDS:
        return "planning writer run"
    return "writer draft"
