"""Proposal-scoped review actions in the app's existing single-workspace access model."""

import json
from uuid import UUID
from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from sqlmodel import select
from app.api.deps import SessionDep
from app.models import AgentConfig, Proposal
from app.models.adversarial import (
    ReviewPanel,
    ReviewRound,
    ReviewJob,
    ReviewAttempt,
    ReviewFinding,
    now,
)
from app.schemas.adversarial import PanelConfig, StartReview, FindingAnswer
from app.services.adversarial import service, store
from app.services.adversarial.transport import HermesTransport, TransportError

router = APIRouter(tags=["adversarial review"])


@router.get("/adversarial/config")
def get_config(session: SessionDep):
    return store.config(session)


@router.put("/adversarial/config")
def set_config(payload: PanelConfig, session: SessionDep):
    if payload.schema_version != "2.0":
        raise HTTPException(
            422, "New panels require the four-role, four-model registry (schema 2.0)."
        )
    record = session.exec(
        select(AgentConfig)
        .where(AgentConfig.agent_key == "proposal_adversarial_panel")
        .order_by(AgentConfig.updated_at.desc())
    ).first()
    if record is None:
        record = AgentConfig(
            name="Adversarial proposal panel", agent_key="proposal_adversarial_panel"
        )
    record.settings_json = payload.model_dump_json()
    record.is_active = True
    record.updated_at = now()
    session.add(record)
    session.commit()
    return payload


@router.post("/adversarial/preflight")
def preflight(session: SessionDep):
    cfg = store.config(session)
    transport = HermesTransport(cfg)
    results = []
    for reviewer in cfg.reviewers:
        try:
            transport.preflight(reviewer)
            results.append(dict(profile=reviewer.profile, ready=True, error=None))
        except Exception as exc:
            results.append(
                dict(
                    profile=reviewer.profile,
                    ready=False,
                    error=str(exc)
                    if isinstance(exc, TransportError)
                    else "Reviewer configuration is unavailable.",
                )
            )
    return {"ready": all(r["ready"] for r in results), "reviewers": results}


PREFIX = "/proposals/{proposal_id}/adversarial-reviews"


@router.get("/proposals/{proposal_id}/automatic-review")
def automatic_review(
    proposal_id: UUID, session: SessionDep, run_id: UUID | None = None
):
    from app.services.adversarial.dispatch import automatic_result

    try:
        return automatic_result(session, proposal_id, run_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post(PREFIX, status_code=202)
def start_review(proposal_id: UUID, payload: StartReview, session: SessionDep):
    try:
        return service.detail(session, service.start(session, proposal_id, payload))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get(PREFIX)
def list_reviews(proposal_id: UUID, session: SessionDep):
    if not session.get(Proposal, proposal_id):
        raise HTTPException(404, "Proposal not found")
    return [
        service.detail(session, p)
        for p in session.exec(
            select(ReviewPanel)
            .where(ReviewPanel.proposal_id == proposal_id)
            .order_by(ReviewPanel.created_at.desc())
        ).all()
    ]


def owned(session, proposal_id, panel_id):
    try:
        return service.get_panel(session, proposal_id, panel_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get(PREFIX + "/{panel_id}")
def get_review(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    return service.detail(session, owned(session, proposal_id, panel_id))


@router.post(PREFIX + "/{panel_id}/cancel")
def cancel_review(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    panel = owned(session, proposal_id, panel_id)
    if panel.status not in service.ACTIVE:
        raise HTTPException(409, "Review is already finished")
    panel.cancel_requested = True
    session.add(panel)
    session.commit()
    return service.detail(session, panel)


@router.post(PREFIX + "/{panel_id}/retry-failed")
def retry_review(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    panel = owned(session, proposal_id, panel_id)
    if (
        panel.status != "needs_review"
        or panel.selected_run_id
        or panel.cancel_requested
    ):
        raise HTTPException(
            409, "Start a fresh review for a corrected or already selected draft"
        )
    cfg = PanelConfig.model_validate_json(panel.config_json)
    round = session.exec(
        select(ReviewRound)
        .where(ReviewRound.panel_id == panel_id)
        .order_by(ReviewRound.number.desc())
    ).first()
    changed = False
    for job in session.exec(
        select(ReviewJob).where(
            ReviewJob.round_id == round.id, ReviewJob.status == "failed"
        )
    ).all():
        attempts = session.exec(
            select(ReviewAttempt).where(ReviewAttempt.job_id == job.id)
        ).all()
        if len(attempts) < cfg.max_attempts_per_job:
            job.status = "queued"
            job.error = None
            session.add(job)
            changed = True
    if not changed:
        raise HTTPException(
            409, "No retryable failed jobs remain within this panel’s budget"
        )
    round.status = "queued"
    panel.status = "queued"
    panel.completed_at = None
    panel.error = None
    session.add(round)
    session.add(panel)
    session.commit()
    return service.detail(session, panel)


@router.post(PREFIX + "/{panel_id}/findings/{finding_id}/answer")
def answer_finding(
    proposal_id: UUID,
    panel_id: UUID,
    finding_id: UUID,
    payload: FindingAnswer,
    session: SessionDep,
):
    owned(session, proposal_id, panel_id)
    finding = session.get(ReviewFinding, finding_id)
    round = session.get(ReviewRound, finding.round_id) if finding else None
    if not round or round.panel_id != panel_id:
        raise HTTPException(404, "Finding not found")
    finding.answer = payload.answer
    finding.answered_at = now()
    session.add(finding)
    session.commit()
    return {
        "recorded": True,
        "message": "Response recorded. A fresh complete review is required to resolve the concern.",
    }


@router.get(PREFIX + "/{panel_id}/rounds/{round_id}/packet")
def get_packet(proposal_id: UUID, panel_id: UUID, round_id: UUID, session: SessionDep):
    owned(session, proposal_id, panel_id)
    round = session.get(ReviewRound, round_id)
    if not round or round.panel_id != panel_id:
        raise HTTPException(404, "Round not found")
    return {
        "packet": json.loads(round.packet_json),
        "draft": json.loads(round.draft_json),
    }


@router.get(PREFIX + "/{panel_id}/attempts/{attempt_id}")
def get_attempt(
    proposal_id: UUID, panel_id: UUID, attempt_id: UUID, session: SessionDep
):
    owned(session, proposal_id, panel_id)
    attempt = session.get(ReviewAttempt, attempt_id)
    job = session.get(ReviewJob, attempt.job_id) if attempt else None
    round = session.get(ReviewRound, job.round_id) if job else None
    if not round or round.panel_id != panel_id:
        raise HTTPException(404, "Attempt not found")
    return attempt


@router.get(PREFIX + "/{panel_id}/report", response_class=PlainTextResponse)
def download_report(proposal_id: UUID, panel_id: UUID, session: SessionDep):
    panel = owned(session, proposal_id, panel_id)
    data = service.detail(session, panel)
    lines = [
        f"# Adversarial review — {panel.verdict}",
        f"Status: {panel.status}",
        f"Selected round: {panel.selected_round_id or 'none'}",
        f"Current approval: {data['approval_current']}",
        f"Measured tokens: {panel.tokens_used if panel.tokens_used is not None else 'unknown / incomplete'}",
        "Cost: unknown. Scores rank reviewed drafts; they are not an award probability or compliance certification.",
    ]
    for r in data["rounds"]:
        report = r["report"]
        lines += [
            f"\n## Round {r['number']} — {r['verdict']} — {r['score']}/100",
            f"Packet SHA-256: {r['packet_hash']}",
            report.get("summary", "Pending"),
            report.get("score_explanation", ""),
        ]
        for job in r["jobs"]:
            lines.append(
                f"- {job['role'].upper()} / {job['expected_model']} / shot {job['shot']}: {job['status']}. {job['error'] or ''}"
            )
        for f in r["findings"]:
            lines += [
                f"\n### {f['severity'].upper()}: {f['category']}",
                f"Location: {f['location']}",
                f"Claim: {f['claim']}",
                f"Evidence: {f['source_location'] or 'not supplied'} — {f['source_quote'] or ''}",
                f"Concern: {f['explanation']}",
                f"Client impact: {f['client_impact']}",
                f"Fix: {f['required_fix']}",
                f"Recheck: {f['verification_step']}",
                f"Reviewer jobs: {', '.join(f['provenance'])}",
                f"Owner response: {f['answer'] or 'none'}",
            ]
    return PlainTextResponse(
        "\n\n".join(lines),
        headers={"Content-Disposition": f'attachment; filename="review-{panel.id}.md"'},
    )
