"""Durable automatic dispatch and the polling contract for the one-time review.

A fresh draft is reviewed once; the writer's master revision (if any) becomes the finalized
draft. finalized_run_id tells callers which draft to use once the review is terminal."""

import json
import logging
from sqlmodel import Session, select
from app.core import plan_features
from app.models import AgentRun, Proposal
from app.models.adversarial import ReviewDispatch, ReviewFinding, ReviewPanel
from app.schemas.adversarial import StartReview
from app.services.adversarial import service, store
from app.services.proposal_writer_service import _latest_writer_run

log = logging.getLogger(__name__)


DISABLED_NOTE = "Automatic review was off when this draft was written."



def automatic_review_applies(proposal, cfg) -> bool:
    """Whether a fresh draft gets the automatic panel review.

    Membership (tenant) proposals never do. Updraft marketplace drafts (``upwork_safe``) skip it
    for now: owner decision 2026-12-14, because the mixed panel models thrash the local GPUs.
    Manual review stays available for both owner-run kinds.
    """
    return bool(
        proposal.membership_id is None
        and not proposal.upwork_safe
        and cfg.enabled
        and cfg.auto_review_on_draft
    )

def settle_disabled(session):
    """Settle queued dispatches as 'disabled' (terminal) while automatic review is off.

    The review runs once, right after the writer writes. Drafts written while the panel or
    automatic review is off are never reviewed (and revised) later in a burst when it is
    switched on; the owner can still start a review manually. Commits nothing itself."""
    count = 0
    proposal_ids = {}
    for item in session.exec(
        select(ReviewDispatch).where(
            ReviewDispatch.status == "queued", ReviewDispatch.panel_id == None  # noqa: E711
        )
    ).all():
        item.status = "disabled"
        item.error = DISABLED_NOTE
        session.add(item)
        count += 1
        proposal_ids[item.proposal_id] = None
    if proposal_ids:
        from app.services.layout import editor

        for proposal_id in proposal_ids:
            editor.try_enqueue(session, proposal_id, reason="review_disabled")
    return count


def _settle_not_dispatched(s, item, proposal):
    """A queued draft that gets no review (review is off for its workspace, or its plan has none): settled 'disabled',
    terminal, never reviewed later. Commits."""
    item.status = "disabled"
    item.error = DISABLED_NOTE
    s.add(item)
    from app.services.layout import editor

    editor.try_enqueue(s, proposal.id, reason="review_disabled")
    s.commit()


def dispatch_pending(engine):
    with Session(engine) as s:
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
            proposal = s.get(Proposal, item.proposal_id)
            if proposal is None:
                continue
            # The plan first: a workspace whose plan has no review (a Sales Rep workspace, or one that was downgraded after
            # the draft was queued) is settled like a disabled one and its configuration is not consulted. A review
            # already running is not touched here: it finishes.
            if not plan_features.allows(proposal.organization_id, plan_features.REVIEW):
                _settle_not_dispatched(s, item, proposal)
                continue
            cfg = store.config(s, proposal.organization_id)
            if not automatic_review_applies(proposal, cfg):
                _settle_not_dispatched(s, item, proposal)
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
            except plan_features.FeatureNotInPlan:
                s.rollback()  # the plan changed between the check above and the start: settled like the check
                _settle_not_dispatched(s, s.get(ReviewDispatch, run_id), proposal)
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


def round_claims(round, report=None):
    """The round's claims: stored on its report, or derived for a round written before WS11.
    Empty only when there is no report yet; a report that cannot be read or derived is logged and
    also yields [], which callers must not mistake for "no findings". `report` is the parsed
    report when the caller already has it."""
    from app.services.adversarial import clusters

    if not round:
        return []
    try:
        if report is None:
            report = json.loads(round.report_json or "{}")
        if not report:
            return []
        if report.get("clusters") is not None:
            return report["clusters"]
        return clusters.derive(report, json.loads(round.packet_json or "{}"))
    except Exception:
        log.exception("Claims could not be derived for round %s", round.id)
        return []


def _shared_answer(session, round, members):
    """The owner's answer to a claim: the latest of its member findings' answers, or None."""
    if not round or not members:
        return None
    rows = session.exec(
        select(ReviewFinding).where(
            ReviewFinding.round_id == round.id,
            ReviewFinding.stable_key.in_(list(members)),
            ReviewFinding.answer != None,  # noqa: E711
        )
    ).all()
    rows = [r for r in rows if r.answer]
    if not rows:
        return None
    return max(rows, key=lambda r: r.answered_at.timestamp() if r.answered_at else 0).answer


def _owner_needed(session, round, revision, report=None, read=None):
    """Every claim the master revision left for the owner, none dropped. A master_revision/2
    decision is a claim; a /1 decision is a finding, so decided findings are folded into the
    claim that holds them (highest severity, first rationale). Each carries the owner's answer
    and its status; `read` is the panel's answers.state when the caller already has it."""
    from app.services.adversarial import answers
    from app.services.adversarial.clusters import SEVERITY_RANK

    pending = [
        d for d in (revision["decisions"] if revision else []) if d.get("decision") == "owner_needed"
    ]
    claims = {
        c["cluster_key"]: c for c in (read["claims"] if read else round_claims(round, report))
    }
    items = {}
    for n, d in enumerate(pending):
        key = d.get("cluster_key")
        legacy = "stable_key" in d
        slot = key or ("decision", n)
        c = claims.get(key) or {}
        if slot in items:
            item = items[slot]
            if SEVERITY_RANK.get(d.get("severity"), 0) > SEVERITY_RANK.get(item["severity"], 0):
                item["severity"] = d.get("severity")
            continue
        members = list(c.get("members") or d.get("members") or [])
        items[slot] = {
            "cluster_key": key,
            **({"stable_key": d["stable_key"]} if legacy and not c else {}),
            "severity": d.get("severity"),
            "section": d.get("section") or c.get("section"),
            "summary": d.get("summary"),
            "rationale": d.get("rationale"),
            "reviewers": c.get("reviewers"),
            "members": members,
        }
    if items and read is None:
        panel = session.get(ReviewPanel, round.panel_id) if round else None
        read = answers.state(session, panel, report) if panel else None
    shared = read["answers"] if read else {}
    statuses = read["statuses"] if read else {}
    out = []
    for item in items.values():
        key = item["cluster_key"]
        answer = shared.get(key) if key in claims else _shared_answer(session, round, item["members"])
        status = "unanswered" if answer is None else statuses.get(key, "pending")
        out.append(dict(item, answer=answer, answer_status=status))
    return out


def open_owner_questions(session, run):
    """The claims the review of the writer run `run` left for the owner that still wait: not answered, or answered and
    not applied yet (answer_status other than "applied"). They are automatic_result's owner_needed, read the same way,
    so Home's wheel and the review page agree. [] for a draft with no review, or one whose review left nothing."""
    from app.services.adversarial import answers

    panel, _ = service.panel_for_run(session, run)
    panel = panel or service.review_before_prices(session, run)
    if not panel:
        return []
    round = service.first_round(session, panel.id)
    report = json.loads(round.report_json) if round and round.status == "completed" else {}
    revision = service.revision_detail(session, panel)
    read = answers.state(session, panel, report or None)
    return [
        item for item in _owner_needed(session, round, revision, report or None, read)
        if item["answer_status"] != "applied"
    ]


def _authored_count(session, panel, revision):
    from app.services.adversarial import answers

    found = list((revision or {}).get("authored_sentences") or [])
    if panel:
        found += [a for a in answers.authored_in_passes(session, panel) if a not in found]
    return len(found)


def automatic_result(session, proposal_id, run_id=None):
    from app.services.adversarial import answers
    from app.services.adversarial.revision import empty_counts

    proposal = session.get(Proposal, proposal_id)
    if not proposal:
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
    cfg = store.config(session, proposal.organization_id)
    entitled = plan_features.allows(proposal.organization_id, plan_features.REVIEW)  # the plan's, then the configuration's
    automatic = entitled and automatic_review_applies(proposal, cfg)
    panel, dispatch = service.panel_for_run(session, run)
    status = panel.status if panel else dispatch.status if dispatch else "not_requested"
    if not panel and not dispatch and run and run.status in {"running", "failed"}:
        status = "draft_running" if run.status == "running" else "draft_failed"
    if (
        not panel
        and dispatch
        and dispatch.status == "queued"
        and not automatic
    ):
        status = "disabled"
    # A person saved prices while the review ran: it is still this draft's review, and it goes on.
    if not panel and run and (going := service.running_panel(session, proposal_id, run)):
        panel, status = going, going.status
    # Only the prices changed since the last review: it still counts for every other section.
    prices_changed = False
    if not panel and status in {"disabled", "not_requested"} and (earlier := service.review_before_prices(session, run)):
        panel, status, prices_changed = earlier, earlier.status, True
    terminal = status in TERMINAL_STATUSES
    round = service.first_round(session, panel.id) if panel else None
    report = (
        json.loads(round.report_json) if round and round.status == "completed" else {}
    )
    revision = service.revision_detail(session, panel) if panel else None
    revision_run_id = revision["run_id"] if revision else None
    # Read the answers (and so the last pass) before the finalized draft. On Postgres each statement sees what was
    # committed when it ran, so a pass that completes between two reads must not show as completed while the finalized
    # draft was read before it: read in this order, a pass shown completed is already the finalized draft.
    # The last pass is read before the claim statuses for the same reason: a pass shown finished is counted in them.
    last_pass = answers.latest_pass(session, panel) if panel else None
    read = answers.state(session, panel, report or None) if panel else None
    owner_needed = _owner_needed(session, round, revision, report or None, read)
    answer_summary = (
        answers.summary(session, panel, owner_needed, read, last_pass)
        if panel
        else dict(answered=0, pending=0, owner_needed=0, can_apply=False, last_pass=None)
    )
    if prices_changed:
        finalized = str(run.id)  # the draft the review left, with the new prices
    elif panel and (revision_run_id or terminal):
        # The latest completed answer pass's draft, else the master revision, else the base.
        finalized = str(answers.finalized_run_id(session, panel))
    elif run and terminal and status != "draft_failed":
        finalized = str(run.id)
    else:
        finalized = None
    current = _latest_writer_run(session, proposal_id)
    from app.services import intake_hold, model_rotation
    from app.services.adversarial import held_changes

    return dict(
        manual_review_enabled=proposal.membership_id is None and entitled and cfg.enabled,
        automatic_enabled=automatic,
        writer_run_id=str(run.id) if run else None,
        status=status,
        terminal=terminal,
        # "model rotation pending" while this review is queued and not started and a model rotation waits for the
        # host, "gateway restart pending" while spine holds Proposer intake (10-20): the review worker starts nothing
        # until then. None otherwise (read time only).
        held=(model_rotation.held() or intake_hold.held_reason(session)) if status == "queued" else None,
        panel_id=str(panel.id) if panel else None,
        # The review is of the draft before its prices changed. Nothing else in the draft is new.
        prices_changed_since=prices_changed,
        verdict=panel.verdict if panel and round and round.status == "completed" else None,
        score=round.score if report else None,
        coverage_complete=report.get("coverage_complete") if report else None,
        valid_reviews=report.get("valid_reviews") if report else None,
        expected_reviews=report.get("expected_reviews") if report else None,
        revision_status=panel.revision_status if panel else None,
        # "held": a file was made while the review ran, so its changes wait for a press (POST .../revision/use). How many
        # changes that is, for "The review is finished. It suggests N changes.": the sections that read differently in
        # the revised draft, the same list GET .../revision/changes gives ("See them").
        suggested_changes=len(held_changes.waiting(session, panel)),
        revision_run_id=revision_run_id,
        selected_run_id=revision_run_id,
        finalized_run_id=finalized,
        finalized_is_current=bool(current and finalized == str(current.id)),
        decisions=revision["counts"] if revision else empty_counts(),
        owner_needed=owner_needed,
        # Owner answers per claim and the latest answer pass.
        answers=answer_summary,
        # New wording the writer authored in the finalized draft, by the master revision and by
        # every completed answer pass (listed in the panel detail and the report): more than zero
        # means the owner reads it before sending.
        authored_count=_authored_count(session, panel, revision),
        # Round 6 (K4): sentences the commitment auditor flagged and removed before saving.
        commitment_flags=((revision or {}).get("commitment_audit") or {}).get("flag_count", 0),
        report_path=f"/proposals/{proposal_id}/adversarial-reviews/{panel.id}/report"
        if panel
        else None,
        # Older disabled dispatch records included instructions to start a manual review,
        # even for a workspace whose reviewer panel is disabled today.
        error=DISABLED_NOTE if status == "disabled" else panel.error if panel else dispatch.error if dispatch else None,
    )
