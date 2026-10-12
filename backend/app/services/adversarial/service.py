"""Panel lifecycle and immutable revision APIs. Workers own inference, never HTTP requests."""

import json
from uuid import uuid4
from sqlmodel import select
from app.models import Proposal
from app.models.adversarial import (
    ReviewPanel,
    ReviewRound,
    ReviewJob,
    ReviewAttempt,
    ReviewFinding,
    ReviewExport,
    ReviewCorrection,
    ReviewDispatch,
)
from app.schemas.adversarial import PanelConfig
from app.services.adversarial import store
from app.services.adversarial.packet import build_packet, canonical, digest
from app.services.proposal_writer_service import _latest_writer_run

ACTIVE = {"queued", "running", "redrafting"}


def start(session, proposal_id, request, expected_run_id=None):
    proposal = session.get(Proposal, proposal_id)
    if not proposal:
        raise ValueError("Proposal not found")
    cfg = store.config(session)
    if not cfg.enabled:
        raise ValueError(
            "Adversarial review is disabled. Validate reviewer routes and enable the dedicated panel configuration first."
        )
    latest = _latest_writer_run(session, proposal_id)
    if not latest or latest.status in {"running", "failed"}:
        raise ValueError("Generate a completed proposal draft first")
    owner = str(uuid4())
    key = "start:" + str(proposal_id)
    if not store.acquire(session.get_bind(), key, owner, 30):
        raise ValueError("Another review is starting for this proposal")
    try:
        session.expire_all()
        latest = _latest_writer_run(session, proposal_id)
        if not latest or latest.status in {"running", "failed"}:
            raise ValueError("Generate a completed proposal draft first")
        if expected_run_id and latest.id != expected_run_id:
            raise ValueError("Draft was superseded before review could start")
        dispatch = session.get(ReviewDispatch, latest.id)
        if expected_run_id and dispatch and dispatch.panel_id:
            return session.get(ReviewPanel, dispatch.panel_id)
        active = session.exec(
            select(ReviewPanel).where(
                ReviewPanel.proposal_id == proposal_id, ReviewPanel.status.in_(ACTIVE)
            )
        ).first()
        if active:
            raise ValueError("A review is already active for this proposal")
        cfg.max_rounds = min(request.max_rounds, cfg.max_rounds)
        cfg.shots_per_role_model = request.shots_per_role_model
        packet = build_packet(
            session, proposal, json.loads(latest.output_json), str(latest.id)
        )
        if len(canonical(packet).encode()) > cfg.max_packet_bytes:
            raise ValueError(
                "Evidence packet exceeds the configured capacity; nothing was truncated or dispatched"
            )
        from app.services.adversarial.worker import reserve_size

        if reserve_size(packet, cfg) > cfg.context_window_tokens:
            raise ValueError(
                "Complete evidence and output reservation exceed the configured reviewer context; nothing was truncated"
            )
        panel = ReviewPanel(
            proposal_id=proposal_id,
            base_run_id=latest.id,
            config_json=cfg.model_dump_json(),
            request_json=request.model_dump_json(),
            baseline_hash=packet["content_sha256"],
        )
        session.add(panel)
        session.flush()
        create_round(session, panel, json.loads(latest.output_json), packet, 1, cfg)
        if dispatch:
            dispatch.panel_id = panel.id
            dispatch.status = "dispatched"
            dispatch.error = None
            session.add(dispatch)
        session.commit()
        session.refresh(panel)
        return panel
    finally:
        store.release(session.get_bind(), key, owner)


def create_round(session, panel, raw, packet, number, cfg):
    packet = dict(packet, panel_run_id=str(panel.id), round=number)
    packet.pop("packet_sha256", None)
    packet["packet_sha256"] = digest(packet)
    round = ReviewRound(
        panel_id=panel.id,
        number=number,
        revision_id=packet["proposal_revision_id"],
        packet_json=canonical(packet),
        packet_hash=packet["packet_sha256"],
        content_hash=packet["content_sha256"],
        draft_json=canonical(raw),
        expected_jobs=len(cfg.reviewers) * cfg.shots_per_role_model,
    )
    session.add(round)
    session.flush()
    # Rotate family order each round; every round still includes the entire matrix.
    offset = ((number - 1) * len({r.role for r in cfg.reviewers})) % len(cfg.reviewers)
    reviewers = cfg.reviewers[offset:] + cfg.reviewers[:offset]
    for position, reviewer in enumerate(reviewers):
        for shot in range(1, cfg.shots_per_role_model + 1):
            session.add(
                ReviewJob(
                    round_id=round.id,
                    role=reviewer.role,
                    profile=reviewer.profile,
                    expected_model=reviewer.expected_model,
                    shot=shot,
                    dispatch_order=position * cfg.shots_per_role_model + shot,
                )
            )
    session.flush()
    return round


def get_panel(session, proposal_id, panel_id):
    panel = session.get(ReviewPanel, panel_id)
    if not panel or panel.proposal_id != proposal_id:
        raise LookupError("Review not found")
    return panel


def detail(session, panel):
    data = panel.model_dump(mode="json")
    data["config"] = json.loads(data.pop("config_json"))
    data["options"] = json.loads(data.pop("request_json"))
    data["rounds"] = []
    for r in session.exec(
        select(ReviewRound)
        .where(ReviewRound.panel_id == panel.id)
        .order_by(ReviewRound.number)
    ).all():
        row = r.model_dump(mode="json", exclude={"draft_json", "packet_json"})
        row["report"] = json.loads(row.pop("report_json"))
        correction = session.exec(
            select(ReviewCorrection).where(ReviewCorrection.round_id == r.id)
        ).first()
        row["correction"] = (
            correction.model_dump(mode="json", exclude={"candidate_json"})
            if correction
            else None
        )
        row["jobs"] = []
        for j in session.exec(
            select(ReviewJob)
            .where(ReviewJob.round_id == r.id)
            .order_by(ReviewJob.profile, ReviewJob.shot)
        ).all():
            item = j.model_dump(mode="json")
            item["attempts"] = []
            for a in session.exec(
                select(ReviewAttempt)
                .where(ReviewAttempt.job_id == j.id)
                .order_by(ReviewAttempt.number)
            ).all():
                attempt = a.model_dump(
                    mode="json",
                    exclude={"raw_response", "metadata_json", "result_json"},
                )
                attempt["result"] = json.loads(a.result_json) if a.result_json else None
                item["attempts"].append(attempt)
            row["jobs"].append(item)
        row["findings"] = [
            dict(
                f.model_dump(mode="json", exclude={"payload_json"}),
                **json.loads(f.payload_json),
            )
            for f in session.exec(
                select(ReviewFinding).where(ReviewFinding.round_id == r.id)
            ).all()
        ]
        data["rounds"].append(row)
    data["approval_current"] = False
    if panel.verdict == "PASS" and panel.selected_round_id:
        try:
            selected = session.get(ReviewRound, panel.selected_round_id)
            latest = _latest_writer_run(session, panel.proposal_id)
            registry_current = (
                store.config(session).reviewers
                == PanelConfig.model_validate_json(panel.config_json).reviewers
            )
            data["approval_current"] = bool(
                registry_current
                and latest
                and build_packet(
                    session,
                    session.get(Proposal, panel.proposal_id),
                    json.loads(latest.output_json),
                    str(latest.id),
                )["content_sha256"]
                == selected.content_hash
            )
        except (ValueError, KeyError):
            pass
    return data


def delivery_guard(session, proposal_id):
    latest = _latest_writer_run(session, proposal_id)
    dispatch = session.get(ReviewDispatch, latest.id) if latest else None
    cfg = store.config(session)
    if cfg.enabled and cfg.auto_review_on_draft and dispatch and not dispatch.panel_id:
        raise ValueError(
            "Automatic review is pending for this draft. Preview remains available."
        )
    panel = session.exec(
        select(ReviewPanel)
        .where(ReviewPanel.proposal_id == proposal_id)
        .order_by(ReviewPanel.created_at.desc())
    ).first()
    if not panel:
        return None
    required = any(
        json.loads(p.request_json)["require_pass_for_export"]
        for p in session.exec(
            select(ReviewPanel).where(ReviewPanel.proposal_id == proposal_id)
        ).all()
    )
    if not required:
        return None
    if (
        panel.verdict != "PASS"
        or panel.status != "completed"
        or not detail(session, panel)["approval_current"]
    ):
        raise ValueError(
            "Adversarial review has not approved this exact package. Review the concerns or run a fresh panel after edits. Preview remains available."
        )
    return panel


def bind_export(session, document, panel):
    if panel:
        r = session.get(ReviewRound, panel.selected_round_id)
        session.merge(
            ReviewExport(
                document_id=document.id, panel_id=panel.id, content_hash=r.content_hash
            )
        )
        session.commit()


def guard_download(session, proposal_id, document_id):
    panel = delivery_guard(session, proposal_id)
    if panel:
        binding = session.get(ReviewExport, document_id)
        r = session.get(ReviewRound, panel.selected_round_id)
        if not binding or binding.content_hash != r.content_hash:
            raise ValueError(
                "This export predates the approved package. Generate a new export."
            )


def delete_reviews(session, proposal_id):
    """Respect foreign keys and do not delete a panel while a worker is using its evidence."""
    from sqlalchemy import delete

    panels = list(
        session.exec(
            select(ReviewPanel).where(ReviewPanel.proposal_id == proposal_id)
        ).all()
    )
    if any(p.status in ACTIVE for p in panels):
        raise ValueError(
            "Cancel the active adversarial review before deleting this proposal"
        )
    session.execute(
        delete(ReviewDispatch).where(ReviewDispatch.proposal_id == proposal_id)
    )
    for p in panels:
        for r in session.exec(
            select(ReviewRound).where(ReviewRound.panel_id == p.id)
        ).all():
            for j in session.exec(
                select(ReviewJob).where(ReviewJob.round_id == r.id)
            ).all():
                session.execute(
                    delete(ReviewAttempt).where(ReviewAttempt.job_id == j.id)
                )
                session.execute(delete(ReviewJob).where(ReviewJob.id == j.id))
            session.execute(delete(ReviewFinding).where(ReviewFinding.round_id == r.id))
            session.execute(
                delete(ReviewCorrection).where(ReviewCorrection.round_id == r.id)
            )
            session.execute(delete(ReviewRound).where(ReviewRound.id == r.id))
        session.execute(delete(ReviewExport).where(ReviewExport.panel_id == p.id))
        session.execute(delete(ReviewPanel).where(ReviewPanel.id == p.id))
