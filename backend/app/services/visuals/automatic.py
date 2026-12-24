"""Queue covers for finalized drafts and hold document export until the cover is ready."""

from sqlalchemy import exists, func
from sqlmodel import Session, select

from app.core import plan_features
from app.core.config import get_settings
from app.models import AgentRun, Proposal
from app.models.visual import ProposalVisualRequest, ProposalVisualSlot
from app.services.adversarial.service import review_in_progress
from app.services.offers import is_draft
from app.services.proposal_writer_service import _latest_writer_run, lock_proposal_drafts
from app.services.visuals import service


COVER_WAITING = "The cover picture is not ready yet. Wait for it, or export without a cover."
COVER_MISSING = "There is no cover picture yet. Pick or make one under Advanced options, Cover artwork, or export without a cover."


def enabled(proposal) -> bool:
    settings = get_settings()
    since = settings.visuals_auto_cover_since
    return bool(settings.visuals_worker_enabled and since and proposal.created_at
                and service._aware(proposal.created_at) >= service._aware(since)
                and proposal.include_visuals and proposal.membership_id is None)


def entitled(proposal) -> bool:
    """Whether the proposal's plan includes graphical covers (Founder Edition). A workspace whose plan has none gets no
    automatic cover and no export held for one: exporting works on both plans."""
    return plan_features.allows(proposal.organization_id, plan_features.COVERS)


def queue_one(engine) -> None:
    settings = get_settings()
    if not settings.visuals_auto_cover_since or service.credits_exhausted():
        return
    latest = select(
        AgentRun.id, AgentRun.proposal_id, AgentRun.status,
        func.row_number().over(partition_by=AgentRun.proposal_id, order_by=AgentRun.created_at.desc()).label("position"),
    ).where(AgentRun.agent_name == "proposal_writer").subquery()
    with Session(engine) as session:
        rows = session.exec(select(Proposal.id, Proposal.organization_id).join(latest, latest.c.proposal_id == Proposal.id).where(
            Proposal.created_at >= settings.visuals_auto_cover_since,
            Proposal.membership_id.is_(None),
            Proposal.include_visuals.is_(True),
            Proposal.proposal_template == "default",
            Proposal.status == "draft",  # a sent proposal keeps what it shows
            latest.c.position == 1,
            latest.c.status == "completed",
            ~exists().where(ProposalVisualRequest.draft_run_id == latest.c.id),
            ~exists().where(
                ProposalVisualSlot.proposal_id == Proposal.id,
                ProposalVisualSlot.slot == service.JUDGE_SLOT,
                (ProposalVisualSlot.skipped.is_(True) | ProposalVisualSlot.approved_candidate_id.is_not(None)),
            ),
        ).order_by(Proposal.created_at)).all()
    plans: dict = {}  # workspace -> whether its plan has covers; one plan read per workspace per pass
    for proposal_id, organization_id in rows:
        if organization_id not in plans:
            plans[organization_id] = plan_features.allows(organization_id, plan_features.COVERS)
        if not plans[organization_id]:
            continue  # a Sales Rep workspace gets no automatic cover; nothing of it is locked or queued
        with Session(engine) as session:
            lock_proposal_drafts(session, proposal_id)
            proposal = session.get(Proposal, proposal_id)
            if proposal is None or not enabled(proposal) or review_in_progress(session, proposal_id):
                continue
            run = _latest_writer_run(session, proposal_id)
            if run is None or run.status != "completed" or session.exec(
                select(ProposalVisualRequest.id).where(ProposalVisualRequest.draft_run_id == run.id)
            ).first():
                continue
            if not service.judge_eligible(session, proposal):
                continue
            try:
                service.start_generation(session, proposal)
            except (service.VisualConflict, service.VisualRejected, plan_features.FeatureNotInPlan):
                continue
            return


def export_hold(session, proposal) -> str | None:
    """Why a PDF or Word export waits for the automatic cover, in words a person can act on; None when it does not. The
    export route takes `without_cover` as the way past. A sent proposal can get no cover any more, so it never waits."""
    if not is_draft(proposal) or not enabled(proposal) or not entitled(proposal) or not service.judge_eligible(session, proposal):
        return None
    status = service.statuses(session, proposal.id)[service.JUDGE_SLOT]
    if status in {"approved", "skipped"}:
        return None
    request = service.latest_request(session, proposal.id)
    judgement = service.latest_judgement(session, proposal.id, service.JUDGE_SLOT)
    if status != "generating" and (
        status == "failed" or request and request.status == "failed"
        or judgement and judgement.status in {"failed", "rejected", "skipped"}
    ):
        return COVER_MISSING
    return COVER_WAITING
