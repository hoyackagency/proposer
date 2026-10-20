"""Durable automatic dispatch and the polling contract for the one-time review.

A fresh draft is reviewed once; the writer's master revision (if any) becomes the finalized
draft. finalized_run_id tells callers which draft to use once the review is terminal."""

import json
import logging
from sqlmodel import Session, select
from app.models import AgentRun, Proposal
from app.models.adversarial import ReviewDispatch, ReviewPanel
from app.schemas.adversarial import StartReview
from app.services.adversarial import service, store
from app.services.proposal_writer_service import _latest_writer_run

log = logging.getLogger(__name__)


DISABLED_NOTE = (
    "Automatic review was off when this draft was written; it was not reviewed. "
    "Start a review manually if this draft needs one."
)


def settle_disabled(session):
    """Settle queued dispatches as 'disabled' (terminal) while automatic review is off.

    The review runs once, right after the writer writes. Drafts written while the panel or
    automatic review is off are never reviewed (and revised) later in a burst when it is
    switched on; the owner can still start a review manually. Commits nothing itself."""
    count = 0
    for item in session.exec(
        select(ReviewDispatch).where(
            ReviewDispatch.status == "queued", ReviewDispatch.panel_id == None  # noqa: E711
        )
    ).all():
        item.status = "disabled"
        item.error = DISABLED_NOTE
        session.add(item)
        count += 1
    return count


def dispatch_pending(engine):
    with Session(engine) as s:
        cfg = store.config(s)
        if not cfg.enabled or not cfg.auto_review_on_draft:
            if settle_disabled(s):
                s.commit()
            return
        ids = list(
            s.exec(
                select(ReviewDispatch.writer_run_id)
                .where(ReviewDispatch.status == "queued")
                .order_by(ReviewDispatch.created_at)
            ).all()
        )
    for run_id in ids:
        with Session(engine) as s:
            item = s.get(ReviewDispatch, run_id)
            if not item or item.status != "queued":
                continue
            latest = _latest_writer_run(s, item.proposal_id)
            if not latest or latest.id != run_id:
                item.status = "superseded"
                s.add(item)
                s.commit()
                continue
            if s.exec(
                select(ReviewPanel).where(
                    ReviewPanel.proposal_id == item.proposal_id,
                    ReviewPanel.status.in_(service.ACTIVE),
                )
            ).first():
                continue
            try:
                service.start(
                    s,
                    item.proposal_id,
                    StartReview(
                        shots_per_role_model=cfg.shots_per_role_model,
                        master_revision=cfg.master_revision,
                    ),
                    expected_run_id=run_id,
                )
            except ValueError as exc:
                # A concurrent start is transient. Capacity/invalid draft errors need attention.
                if str(exc) in {
                    "Another review is starting for this proposal",
                    "A review is already active for this proposal",
                }:
                    continue
                s.rollback()
                item = s.get(ReviewDispatch, run_id)
                if item and item.status == "queued":
                    item.status = "blocked"
                    item.error = str(exc)
                    s.add(item)
                    s.commit()
                    log.warning(
                        "Automatic review blocked for draft %s: %s", run_id, exc
                    )


TERMINAL_STATUSES = {
    "completed",
    "failed",
    "cancelled",
    "blocked",
    "superseded",
    "disabled",
    "not_requested",
    "draft_failed",
    "needs_review",  # legacy
}
OWNER_NEEDED_LIMIT = 20


def automatic_result(session, proposal_id, run_id=None):
    from app.services.adversarial.revision import empty_counts

    if not session.get(Proposal, proposal_id):
        raise LookupError("Proposal not found")
    run = (
        session.get(AgentRun, run_id)
        if run_id
        else _latest_writer_run(session, proposal_id)
    )
    if run_id and (
        not run or run.proposal_id != proposal_id or run.agent_name != "proposal_writer"
    ):
        raise LookupError("Draft not found")
    cfg = store.config(session)
    panel, dispatch = service.panel_for_run(session, run)
    status = panel.status if panel else dispatch.status if dispatch else "not_requested"
    if not panel and not dispatch and run and run.status in {"running", "failed"}:
        status = "draft_running" if run.status == "running" else "draft_failed"
    if (
        not panel
        and dispatch
        and dispatch.status == "queued"
        and not (cfg.enabled and cfg.auto_review_on_draft)
    ):
        status = "disabled"
    terminal = status in TERMINAL_STATUSES
    round = service.first_round(session, panel.id) if panel else None
    report = (
        json.loads(round.report_json) if round and round.status == "completed" else {}
    )
    revision = service.revision_detail(session, panel) if panel else None
    revision_run_id = revision["run_id"] if revision else None
    if revision_run_id:
        finalized = revision_run_id
    elif panel and terminal:
        finalized = str(panel.base_run_id)
    elif run and terminal and status != "draft_failed":
        finalized = str(run.id)
    else:
        finalized = None
    current = _latest_writer_run(session, proposal_id)
    # Decisions are per claim (cluster_key); a master_revision/1 decision also keeps its stable_key.
    owner_needed = [
        {
            "cluster_key": d.get("cluster_key"),
            **({"stable_key": d["stable_key"]} if "stable_key" in d else {}),
            "severity": d.get("severity"),
            "summary": d.get("summary"),
            "rationale": d.get("rationale"),
        }
        for d in (revision["decisions"] if revision else [])
        if d.get("decision") == "owner_needed"
    ][:OWNER_NEEDED_LIMIT]
    return dict(
        automatic_enabled=cfg.enabled and cfg.auto_review_on_draft,
        writer_run_id=str(run.id) if run else None,
        status=status,
        terminal=terminal,
        panel_id=str(panel.id) if panel else None,
        verdict=panel.verdict if panel and round and round.status == "completed" else None,
        score=round.score if report else None,
        coverage_complete=report.get("coverage_complete") if report else None,
        valid_reviews=report.get("valid_reviews") if report else None,
        expected_reviews=report.get("expected_reviews") if report else None,
        revision_status=panel.revision_status if panel else None,
        revision_run_id=revision_run_id,
        selected_run_id=revision_run_id,
        finalized_run_id=finalized,
        finalized_is_current=bool(current and finalized == str(current.id)),
        decisions=revision["counts"] if revision else empty_counts(),
        owner_needed=owner_needed,
        # New wording the writer authored in the finalized draft (listed in the panel detail and
        # the report): more than zero means the owner reads it before sending.
        authored_count=len((revision or {}).get("authored_sentences") or []),
        # Round 6 (K4): sentences the commitment auditor flagged and removed before saving.
        commitment_flags=((revision or {}).get("commitment_audit") or {}).get("flag_count", 0),
        report_path=f"/proposals/{proposal_id}/adversarial-reviews/{panel.id}/report"
        if panel
        else None,
        error=panel.error if panel else dispatch.error if dispatch else None,
    )
