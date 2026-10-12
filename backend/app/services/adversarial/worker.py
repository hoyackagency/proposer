"""Database-backed queue. Claims survive HTTP disconnects and worker restarts."""

import json
import threading
import time
from datetime import timezone
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from sqlalchemy import update
from sqlmodel import Session, select
from app.models import AgentRun, Proposal
from app.models.adversarial import (
    ReviewPanel,
    ReviewRound,
    ReviewJob,
    ReviewAttempt,
    ReviewFinding,
    ReviewCorrection,
    now,
)
from app.schemas.adversarial import PanelConfig, Reviewer, ReviewResult
from app.services.adversarial import store
from app.services.adversarial.packet import (
    build_packet,
    canonical,
    numbered_packet,
    validate_citations,
)
from app.services.adversarial.redraft import redraft_prose
from app.services.adversarial.report import consolidate, best_round
from app.services.adversarial.service import ACTIVE, create_round
from app.services.adversarial.transport import (
    HermesTransport,
    TransportError,
    UncertainExecution,
    POLICY,
)
from app.services.proposal_writer_service import (
    _latest_writer_run,
    _writer_request_from_run,
)


def elapsed(panel):
    return time.time() - panel.created_at.replace(tzinfo=timezone.utc).timestamp()


def stopped(panel, cfg):
    return panel.cancel_requested or elapsed(panel) >= cfg.max_duration_seconds


def reserve(engine, panel_id, tokens, cfg):
    with Session(engine, expire_on_commit=False) as s:
        result = s.execute(
            update(ReviewPanel)
            .where(
                ReviewPanel.id == panel_id,
                ReviewPanel.cancel_requested == False,
                ReviewPanel.reserved_tokens + tokens <= cfg.token_budget,
            )
            .values(reserved_tokens=ReviewPanel.reserved_tokens + tokens)
        )
        s.commit()
        return bool(result.rowcount)


def reserve_size(packet, cfg):
    # UTF-8 byte count is an intentionally conservative input-token reservation. Provider
    # reasoning/accounting can still be unknown; unknown calls retain their full reservation.
    return (
        len(canonical(numbered_packet(packet)).encode())
        + len(POLICY)
        + len(canonical(ReviewResult.model_json_schema()))
        + cfg.max_output_tokens
        + 1000
    )


def execute_job(engine, job_id, cfg, transport, attestation):
    owner = str(uuid4())
    with Session(engine, expire_on_commit=False) as s:
        job = s.get(ReviewJob, job_id)
        round = s.get(ReviewRound, job.round_id)
        panel = s.get(ReviewPanel, round.panel_id)
        if job.status == "completed":
            return
        profile = job.profile
    key = "profile:" + profile
    uncertain = False
    if store.quarantined(engine, key):
        with Session(engine) as s:
            job = s.get(ReviewJob, job_id)
            job.status = "failed"
            job.error = "Profile has an unknown in-flight request; operator recovery is required."
            s.add(job)
            s.commit()
        return
    # Across all processes/panels. Repeated shots on one profile are serialized.
    while not store.acquire(engine, key, owner, cfg.job_timeout_seconds + 90):
        if store.quarantined(engine, key):
            with Session(engine) as s:
                job = s.get(ReviewJob, job_id)
                job.status = "failed"
                job.error = "Profile quarantined after an uncertain request."
                s.add(job)
                s.commit()
            return
        with Session(engine, expire_on_commit=False) as s:
            if stopped(s.get(ReviewPanel, panel.id), cfg):
                return
        time.sleep(0.25)
    try:
        for _ in range(cfg.max_attempts_per_job):
            with Session(engine, expire_on_commit=False) as s:
                job = s.get(ReviewJob, job_id)
                round = s.get(ReviewRound, job.round_id)
                panel = s.get(ReviewPanel, round.panel_id)
                attempts = list(
                    s.exec(
                        select(ReviewAttempt)
                        .where(ReviewAttempt.job_id == job_id)
                        .order_by(ReviewAttempt.number)
                    ).all()
                )
                if job.status == "completed":
                    return
                # A lost in-flight call has unknown usage and may still be executing upstream.
                # Lease expiry exceeds all transport deadlines; do not resurrect that attempt.
                for previous in attempts:
                    if previous.status == "running":
                        uncertain = True
                        previous.status = "failed"
                        previous.error = (
                            "Worker interrupted; outcome and usage unknown."
                        )
                        previous.completed_at = now()
                        s.add(previous)
                if uncertain:
                    job.status = "failed"
                    job.error = "Interrupted request outcome is unknown; profile requires operator recovery."
                    s.add(job)
                    s.commit()
                    return
                if stopped(panel, cfg) or len(attempts) >= cfg.max_attempts_per_job:
                    job.status = "cancelled" if panel.cancel_requested else "failed"
                    job.error = "Cancelled, timed out, or retry limit reached."
                    s.add(job)
                    s.commit()
                    return
                packet = json.loads(round.packet_json)
                amount = reserve_size(packet, cfg)
                # End the read transaction before a separate budget transaction (SQLite too).
                number = len(attempts) + 1
                reviewer = Reviewer(
                    role=job.role,
                    profile=job.profile,
                    expected_model=job.expected_model,
                )
                s.commit()
            if not reserve(engine, panel.id, amount, cfg):
                with Session(engine, expire_on_commit=False) as s:
                    job = s.get(ReviewJob, job_id)
                    job.status = "failed"
                    job.error = "Token reservation budget exhausted."
                    s.add(job)
                    s.commit()
                return
            with Session(engine, expire_on_commit=False) as s:
                attempt = ReviewAttempt(job_id=job_id, number=number)
                job = s.get(ReviewJob, job_id)
                job.status = "running"
                s.add(job)
                s.add(attempt)
                s.commit()
                s.refresh(attempt)
                attempt_id = attempt.id
            raw = None
            effective = None
            usage = None
            metadata = {}
            result = None
            error = None
            stage = "transport"
            try:
                raw, effective, usage, metadata = transport.review(
                    reviewer, packet, attempt_id, attestation
                )
                stage = "effective model identity"
                if effective != reviewer.expected_model:
                    raise ValueError(
                        "Effective upstream model identity is unknown or mismatched."
                    )
                if metadata.get("configuration_changed"):
                    raise ValueError(
                        "Reviewer configuration changed during this round."
                    )
                stage = "output contract"
                result = ReviewResult.model_validate_json(raw)
                stage = "evidence citations"
                validate_citations(result, packet)
            except UncertainExecution:
                uncertain = True
                error = "Reviewer request outcome is unknown; profile quarantined pending operator recovery."
            except (TransportError, ValueError, KeyError, TypeError):
                # Validation errors can contain source or model text; never put those in logs/UI.
                error = f"Review failed {stage} validation. Inspect the retained attempt audit."
                metadata["failure_stage"] = stage
            except Exception:
                error = (
                    "Unexpected reviewer execution failure; no approval was recorded."
                )
            with Session(engine, expire_on_commit=False) as s:
                attempt = s.get(ReviewAttempt, attempt_id)
                job = s.get(ReviewJob, job_id)
                attempt.raw_response = raw
                attempt.effective_model = effective
                attempt.tokens_used = usage
                attempt.metadata_json = canonical(metadata)
                attempt.completed_at = now()
                attempt.error = error
                attempt.status = "failed" if error else "completed"
                attempt.evidence_valid = not bool(error)
                if not error:
                    attempt.result_json = result.model_dump_json()
                job.status = "failed" if error else "completed"
                job.error = error
                s.add(attempt)
                s.add(job)
                if usage is not None:
                    # Keep actual usage when larger than the estimate; stop subsequent calls.
                    s.execute(
                        update(ReviewPanel)
                        .where(ReviewPanel.id == panel.id)
                        .values(
                            reserved_tokens=ReviewPanel.reserved_tokens - amount + usage
                        )
                    )
                s.commit()
            if not error or uncertain:
                return  # Negative verdicts are valid completions, never retried.
    finally:
        if uncertain:
            store.quarantine(engine, key, owner)
        else:
            store.release(engine, key, owner)


def aggregate(engine, round_id):
    with Session(engine, expire_on_commit=False) as s:
        round = s.get(ReviewRound, round_id)
        reviews = []
        for job in s.exec(
            select(ReviewJob).where(ReviewJob.round_id == round_id)
        ).all():
            if job.status != "completed":
                continue
            attempt = s.exec(
                select(ReviewAttempt)
                .where(
                    ReviewAttempt.job_id == job.id, ReviewAttempt.status == "completed"
                )
                .order_by(ReviewAttempt.number.desc())
            ).first()
            if attempt and attempt.evidence_valid:
                reviews.append(
                    (str(job.id), ReviewResult.model_validate_json(attempt.result_json))
                )
        report = consolidate(
            reviews, round.expected_jobs, json.loads(round.packet_json)
        )
        round.report_json = canonical(report)
        round.verdict = report["verdict"]
        round.score = report["score"]
        round.status = "completed"
        s.add(round)
        for item in report["findings"]:
            existing = s.exec(
                select(ReviewFinding).where(
                    ReviewFinding.round_id == round_id,
                    ReviewFinding.stable_key == item["stable_key"],
                )
            ).first()
            if not existing:
                s.add(
                    ReviewFinding(
                        round_id=round_id,
                        stable_key=item["stable_key"],
                        payload_json=canonical(item),
                    )
                )
        s.commit()
        return report


def unchanged(session, panel):
    proposal = session.get(Proposal, panel.proposal_id)
    latest = _latest_writer_run(session, panel.proposal_id)
    if not latest or latest.id != panel.base_run_id:
        return False
    packet = build_packet(
        session, proposal, json.loads(latest.output_json), str(latest.id)
    )
    return packet["content_sha256"] == panel.baseline_hash


def finish(engine, panel_id, error=None):
    with Session(engine, expire_on_commit=False) as s:
        panel = s.get(ReviewPanel, panel_id)
        rounds = list(
            s.exec(
                select(ReviewRound)
                .where(ReviewRound.panel_id == panel_id)
                .order_by(ReviewRound.number)
            ).all()
        )
        selected = best_round(rounds)
        jobs = list(
            s.exec(
                select(ReviewJob)
                .join(ReviewRound)
                .where(ReviewRound.panel_id == panel_id)
            ).all()
        )
        attempts = list(
            s.exec(
                select(ReviewAttempt)
                .join(ReviewJob)
                .join(ReviewRound)
                .where(ReviewRound.panel_id == panel_id)
            ).all()
        )
        panel.usage_complete = all(a.tokens_used is not None for a in attempts)
        redrafts = list(
            s.exec(
                select(ReviewCorrection)
                .join(ReviewRound)
                .where(ReviewRound.panel_id == panel_id)
            ).all()
        )
        if any(r.tokens_used is None for r in redrafts):
            panel.usage_complete = False
        panel.tokens_used = (
            sum(a.tokens_used or 0 for a in attempts) if panel.usage_complete else None
        )
        panel.error = error
        panel.verdict = "BLOCKED"
        panel.status = "cancelled" if panel.cancel_requested else "needs_review"
        if selected:
            panel.selected_round_id = selected.id
        cfg = PanelConfig.model_validate_json(panel.config_json)
        exhausted = (
            elapsed(panel) >= cfg.max_duration_seconds
            or panel.reserved_tokens > cfg.token_budget
        )
        if exhausted:
            panel.error = "Review time or token budget exhausted; selected draft still requires review."
        if not panel.cancel_requested and selected and unchanged(s, panel):
            # No new pricing, evidence or scope work: restore the exact highest-ranked reviewed candidate.
            base = s.get(AgentRun, panel.base_run_id)
            approved = selected.verdict == "PASS" and not exhausted and not error
            run = AgentRun(
                proposal_id=panel.proposal_id,
                agent_name="proposal_writer",
                output_json=selected.draft_json,
                input_json=canonical(
                    {
                        **json.loads(base.input_json),
                        "adversarial_panel_id": str(panel.id),
                        "selected_round": selected.number,
                        "reviewed_content_sha256": selected.content_hash,
                    }
                ),
                model_used=base.model_used,
                status="completed" if approved else "needs_review",
                error_message=None
                if approved
                else "Best reviewed draft selected; unresolved adversarial concerns remain.",
            )
            s.add(run)
            s.flush()
            panel.selected_run_id = run.id
            panel.verdict = "PASS" if approved else "BLOCKED"
            panel.status = "completed" if approved else "needs_review"
        elif not panel.cancel_requested and selected:
            panel.error = "Proposal or evidence changed during review. Best candidate retained for inspection; current draft was not replaced."
        for job in jobs:
            if job.status in {"queued", "running"}:
                job.status = "cancelled" if panel.cancel_requested else "failed"
                job.error = (
                    job.error
                    or error
                    or "Panel stopped before this reviewer completed."
                )
                s.add(job)
        panel.completed_at = now()
        s.add(panel)
        s.commit()


def process_panel(
    engine, panel_id, transport_factory=HermesTransport, redrafter=redraft_prose
):
    owner = str(uuid4())
    key = "panel:" + str(panel_id)
    with Session(engine, expire_on_commit=False) as s:
        panel = s.get(ReviewPanel, panel_id)
        if not panel or panel.status not in ACTIVE:
            return
        cfg = PanelConfig.model_validate_json(panel.config_json)
    # Short renewable coordinator claim; profile claims outlive their hard HTTP deadlines.
    if not store.acquire(engine, key, owner, 60):
        return
    heartbeat_stop = threading.Event()
    lease_lost = threading.Event()

    def heartbeat():
        while not heartbeat_stop.wait(15):
            try:
                if not store.renew(engine, key, owner, 60):
                    lease_lost.set()
                    return
            except Exception:
                lease_lost.set()
                return

    threading.Thread(
        target=heartbeat, daemon=True, name="review-lease-heartbeat"
    ).start()
    try:
        transport = transport_factory(cfg)
        with Session(engine, expire_on_commit=False) as s:
            panel = s.get(ReviewPanel, panel_id)
            panel.status = "running"
            s.add(panel)
            s.commit()
        while True:
            if lease_lost.is_set():
                return
            with Session(engine, expire_on_commit=False) as s:
                panel = s.get(ReviewPanel, panel_id)
                if stopped(panel, cfg):
                    break
                if not unchanged(s, panel):
                    finish_error = (
                        "Proposal or evidence changed; automatic correction stopped."
                    )
                    break
                live = store.config(s)
                if not live.enabled or live.reviewers != cfg.reviewers:
                    finish_error = (
                        "Reviewer registry changed or was disabled during the panel."
                    )
                    break
                round = s.exec(
                    select(ReviewRound)
                    .where(ReviewRound.panel_id == panel_id)
                    .order_by(ReviewRound.number.desc())
                ).first()
                round_id = round.id
                number = round.number
                jobs = list(
                    s.exec(
                        select(ReviewJob)
                        .where(ReviewJob.round_id == round_id)
                        .order_by(ReviewJob.dispatch_order)
                    ).all()
                )
            if round.status != "completed":
                attestations = {}
                failures = {}
                # All routes must preflight before any inference dispatch.
                for reviewer in cfg.reviewers:
                    try:
                        attestations[reviewer.profile] = transport.preflight(reviewer)
                    except Exception as exc:
                        failures[reviewer.profile] = (
                            str(exc)
                            if isinstance(exc, TransportError)
                            else "Reviewer preflight failed."
                        )
                if failures:
                    with Session(engine, expire_on_commit=False) as s:
                        for j in jobs:
                            current = s.get(ReviewJob, j.id)
                            if current.status != "completed":
                                current.status = "failed"
                                current.error = failures.get(
                                    j.profile,
                                    "Panel preflight incomplete; no inference was sent.",
                                )
                                s.add(current)
                        s.commit()
                    aggregate(engine, round_id)
                    finish_error = (
                        "Required reviewer preflight failed. Review is BLOCKED."
                    )
                    break
                with ThreadPoolExecutor(max_workers=cfg.concurrency) as pool:
                    futures = [
                        pool.submit(
                            execute_job,
                            engine,
                            j.id,
                            cfg,
                            transport,
                            attestations[j.profile],
                        )
                        for j in jobs
                        if j.status != "completed"
                    ]
                    for future in futures:
                        future.result()
            report = aggregate(engine, round_id)
            with Session(engine, expire_on_commit=False) as s:
                panel = s.get(ReviewPanel, panel_id)
                round = s.get(ReviewRound, round_id)
                if (
                    report["verdict"] == "PASS"
                    or not report["coverage_complete"]
                    or number >= cfg.max_rounds
                    or stopped(panel, cfg)
                    or not json.loads(panel.request_json)["auto_redraft"]
                ):
                    break
                if not unchanged(s, panel):
                    finish_error = "Proposal or evidence changed; correction stopped."
                    break
                previous = s.exec(
                    select(ReviewCorrection).where(
                        ReviewCorrection.round_id == round_id
                    )
                ).first()
                if previous:
                    finish_error = "An interrupted correction is retained for audit; automatic replay is disabled."
                    break
                packet = json.loads(round.packet_json)
                raw = json.loads(round.draft_json)
                writer_request = _writer_request_from_run(
                    s.get(AgentRun, panel.base_run_id)
                )
            if not reserve(
                engine,
                panel_id,
                reserve_size(packet, cfg)
                + len(canonical(report))
                + len(canonical(raw)),
                cfg,
            ):
                finish_error = "Correction token budget exhausted."
                break
            with Session(engine, expire_on_commit=False) as s:
                audit = ReviewCorrection(round_id=round_id)
                s.add(audit)
                s.commit()
                s.refresh(audit)
                audit_id = audit.id
                panel = s.get(ReviewPanel, panel_id)
                panel.status = "redrafting"
                s.add(panel)
                s.commit()
            try:
                import queue

                outcome = queue.Queue(maxsize=1)

                def correct():
                    try:
                        outcome.put(
                            (True, redrafter(raw, packet, report, writer_request))
                        )
                    except Exception:
                        outcome.put((False, None))

                threading.Thread(
                    target=correct, daemon=True, name="review-prose-correction"
                ).start()
                ok, value = outcome.get(
                    timeout=min(
                        cfg.job_timeout_seconds,
                        max(1, cfg.max_duration_seconds - elapsed(panel)),
                    )
                )
                if not ok:
                    raise ValueError("Prose correction failed")
                candidate, correction = value
                if lease_lost.is_set():
                    return
            except Exception:
                with Session(engine, expire_on_commit=False) as s:
                    audit = s.get(ReviewCorrection, audit_id)
                    audit.status = "failed"
                    audit.error = (
                        "Prose correction failed or attempted a protected change."
                    )
                    audit.completed_at = now()
                    s.add(audit)
                    s.commit()
                finish_error = (
                    "Prose correction failed; reviewed candidates were retained."
                )
                break
            with Session(engine, expire_on_commit=False) as s:
                audit = s.get(ReviewCorrection, audit_id)
                audit.status = "completed"
                audit.candidate_json = canonical(candidate)
                audit.correction_json = correction.model_dump_json()
                audit.completed_at = now()
                s.add(audit)
                panel = s.get(ReviewPanel, panel_id)
                if not unchanged(s, panel) or stopped(panel, cfg):
                    s.commit()
                    break
                if candidate == raw:
                    s.commit()
                    finish_error = "No safe prose corrections remain; owner evidence or protected changes are required."
                    break
                packet = build_packet(
                    s, s.get(Proposal, panel.proposal_id), candidate, str(audit.id)
                )
                if len(canonical(packet).encode()) > cfg.max_packet_bytes:
                    s.commit()
                    finish_error = "Corrected packet exceeds reviewer capacity."
                    break
                create_round(s, panel, candidate, packet, number + 1, cfg)
                panel.status = "running"
                s.add(panel)
                s.commit()
        if not lease_lost.is_set():
            finish(engine, panel_id, locals().get("finish_error"))
    except Exception:
        if not lease_lost.is_set():
            finish(
                engine,
                panel_id,
                "Panel execution stopped unexpectedly; partial results retained without approval.",
            )
        raise
    finally:
        heartbeat_stop.set()
        store.release(engine, key, owner)


def run_worker(
    engine,
    stop_event,
    *,
    transport_factory=HermesTransport,
    redrafter=redraft_prose,
    poll_seconds=2,
):
    from app.services.adversarial.dispatch import dispatch_pending
    import logging

    while not stop_event.is_set():
        try:
            dispatch_pending(engine)
            with Session(engine, expire_on_commit=False) as s:
                ids = list(
                    s.exec(
                        select(ReviewPanel.id)
                        .where(ReviewPanel.status.in_(ACTIVE))
                        .order_by(ReviewPanel.created_at)
                    ).all()
                )
            for panel_id in ids:
                if stop_event.is_set():
                    return
                process_panel(engine, panel_id, transport_factory, redrafter)
        except Exception:
            # DB outage or incomplete startup migration: queued work remains durable.
            logging.getLogger(__name__).exception(
                "Adversarial worker iteration failed; durable work retained"
            )
        stop_event.wait(poll_seconds)
