"""Database-backed queue. Claims survive HTTP disconnects and worker restarts.

One review round, then one writer master revision, then the panel settles. No re-review."""

import contextvars
import json
import logging
import queue
import threading
import time
from contextlib import nullcontext
from concurrent.futures import Future, ThreadPoolExecutor
from uuid import UUID, uuid4
from sqlalchemy import update
from sqlmodel import Session, select
from app.core.config import get_settings
from app.models import AgentRun, Proposal
from app.models.adversarial import (
    ReviewAnswerPass,
    ReviewPanel,
    ReviewRound,
    ReviewJob,
    ReviewAttempt,
    ReviewFinding,
    ReviewCorrection,
    now,
)
from app.schemas.adversarial import (
    PanelConfig,
    Reviewer,
    ReviewResult,
    VerifiedReviewResult,
)
from app.services import hermes_client, llm_ledger
from app.services.upload_guard import ParserBusy
from app.services.identity import bound_for_proposal
from app.services.adversarial import store
from app.services.adversarial.packet import (
    attempt_citations,
    build_packet,
    canonical,
    numbered_packet,
    verify_citations,
)
from app.services.adversarial import revision as revision_module
from app.services.adversarial.revision import call_answers_writer, call_auditor, call_writer
from app.services.adversarial.report import consolidate
from app.services.adversarial.service import ACTIVE, drafts_before_prices, first_round, review_options
from app.services.layout import editor
from app.services.offers import SENT_LOCK, is_draft
from app.services.adversarial.transport import (
    HermesTransport,
    MessageTooLarge,
    TransportError,
    UncertainExecution,
    POLICY,
)
from app.services.proposal_writer_service import (
    _latest_writer_run,
    _loads_dict,
    _without_review_markers,
    lock_proposal_drafts,
)


LOG = logging.getLogger(__name__)


def _log_panel_timing(engine, panel_id, started: float) -> None:
    """The review.panel timing line; a failure to read the counts must never affect the panel."""
    try:
        with Session(engine) as s:
            panel = s.get(ReviewPanel, panel_id)
            attempts = len(s.exec(
                select(ReviewAttempt.id).join(ReviewJob, ReviewAttempt.job_id == ReviewJob.id)
                .join(ReviewRound, ReviewJob.round_id == ReviewRound.id).where(ReviewRound.panel_id == panel_id)
            ).all())
            revision = panel.revision_status if panel else None
        LOG.info("review.panel panel=%s ms=%d attempts=%d revision=%s", panel_id,
                 int((time.perf_counter() - started) * 1000), attempts, revision or "none")
    except Exception:
        LOG.warning("review.panel timing line unavailable", exc_info=True)


def elapsed(panel):
    """Seconds since a worker first started the panel; 0 while it is still queued."""
    if panel.started_at is None:
        return 0.0
    return time.time() - panel.started_at.timestamp()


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
    """The token-budget reservation of one review attempt (ReviewPanel.reserved_tokens against cfg.token_budget).

    UTF-8 byte count is an intentionally conservative input-token reservation. Provider reasoning/accounting can still
    be unknown; unknown calls retain their full reservation. This is a budget amount only: whether a packet fits the
    reviewer context is decided by transport.largest_request_size at admission and transport.request_size at send
    (phase 10, D-17), the one measure both use."""
    return (
        len(canonical(numbered_packet(packet)).encode())
        + len(POLICY)
        + len(canonical(ReviewResult.model_json_schema()))
        + cfg.max_output_tokens
        + 1000
    )


def pipeline_cap() -> int:
    """How many panels run at once, and so how many lease slots each reviewer profile has (settings.pipeline_concurrency)."""
    return max(1, int(get_settings().pipeline_concurrency))


QUARANTINED_WHILE_WAITING = "Profile quarantined after an uncertain request."


def _fail_job(engine, job_id, message):
    with Session(engine) as s:
        job = s.get(ReviewJob, job_id)
        job.status = "failed"
        job.error = message
        s.add(job)
        s.commit()


def _wait_lease(engine, take, quarantined, job_id, panel_id, cfg):
    """Poll `take` until it answers a lease key. None when the profile is quarantined meanwhile (the job is failed, within
    one poll) or the panel stopped."""
    while (key := take()) is None:
        if quarantined():
            _fail_job(engine, job_id, QUARANTINED_WHILE_WAITING)
            return None
        with Session(engine, expire_on_commit=False) as s:
            if stopped(s.get(ReviewPanel, panel_id), cfg):
                return None
        time.sleep(0.25)
    return key


def _runtime_target(proposal_id):
    """The membership whose Hermes runtime serves this proposal's reviews in runtime-gateway mode, as text; None in
    single-gateway mode or when the owner cannot be read (then the seat stays environment-wide, the safe side)."""
    from app.services import runtime_resolver

    if not runtime_resolver.gateway_enabled():
        return None
    try:
        return str(runtime_resolver.owner_membership(proposal_id))
    except runtime_resolver.RuntimeUnbound:
        return None


def execute_job(engine, job_id, cfg, transport, attestation):
    owner = str(uuid4())
    with Session(engine, expire_on_commit=False) as s:
        job = s.get(ReviewJob, job_id)
        round = s.get(ReviewRound, job.round_id)
        panel = s.get(ReviewPanel, round.panel_id)
        if job.status == "completed":
            return
        profile = job.profile
    # One numbered lease slot per panel that may run at once (spec B2), so up to pipeline_concurrency panels call one
    # profile together. A panel's shots of one profile are serialized by their own lease first, so a panel holds at
    # most one slot per profile: with slots equal to the panel cap a panel never waits for a slot another panel holds.
    # 10.1-10: the seat is scoped to the runtime the call goes to (the proposal owner's membership in runtime-gateway
    # mode), so a quarantine left by another workspace's runtime no longer refuses this one. An environment-wide
    # quarantine (written before scoping) is still honored until an operator recovers it.
    target = _runtime_target(panel.proposal_id)
    base = store.seat_base(profile, target)
    slots = pipeline_cap()

    def quarantined():
        return store.seat_quarantined(engine, profile, target, slots)

    seconds = cfg.job_timeout_seconds + 90
    shot_key = f"{base}:panel:{panel.id}"
    key = None
    uncertain = False
    if quarantined():
        _fail_job(engine, job_id, "Profile has an unknown in-flight request; operator recovery is required.")
        return
    if _wait_lease(engine, lambda: shot_key if store.acquire(engine, shot_key, owner, seconds) else None,
                   quarantined, job_id, panel.id, cfg) is None:
        return
    # Across all processes/panels: at most `slots` calls on one profile at a time.
    key = _wait_lease(engine, lambda: store.acquire_slot(engine, base, owner, seconds, slots),
                      quarantined, job_id, panel.id, cfg)
    if key is None:
        store.release(engine, shot_key, owner)
        return
    if quarantined():
        # Quarantined between the last check and the claim: give the slot back and stop, as a waiting job does.
        store.release(engine, key, owner)
        store.release(engine, shot_key, owner)
        _fail_job(engine, job_id, QUARANTINED_WHILE_WAITING)
        return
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
            final = False  # a failure no retry can change: record it and stop
            stage = "transport"
            attempt_started = time.perf_counter()
            try:
                with llm_ledger.attribution(
                    "review.attempt", proposal_id=panel.proposal_id, panel_id=panel.id, attempt_id=attempt_id
                ):
                    raw, effective, gateway_usage, metadata = transport.review(
                        reviewer, packet, attempt_id, attestation
                    )
                total = gateway_usage.get("total_tokens") if isinstance(gateway_usage, dict) else None
                usage = total if isinstance(total, int) and not isinstance(total, bool) and total > 0 else None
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
                # Checked per finding (C1): an unverifiable finding is dropped and an
                # unverifiable source cleared, never the review. Only transport and schema
                # failures fail an attempt and retry it.
                result, metadata["citations"] = verify_citations(result, packet)
            except UncertainExecution:
                uncertain = True
                error = "Reviewer request outcome is unknown; profile quarantined pending operator recovery."
            except MessageTooLarge as exc:
                # Refused before anything was sent (the cap shrank after start() measured the packet). The text
                # names roles, counts and the remedy only, never packet text, so it is kept as is. A retry cannot
                # help: the packet does not shrink and the cap does not grow between attempts.
                error = str(exc)
                metadata["failure_stage"] = "message cap"
                final = True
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
            LOG.info("review.attempt panel=%s profile=%s ms=%d tokens=%s", panel.id, reviewer.profile,
                     int((time.perf_counter() - attempt_started) * 1000), usage if usage is not None else "unknown")
            if not error or uncertain or final:
                return  # Negative verdicts are valid completions, never retried; nor is a cap refusal.
    finally:
        # The quarantine sits on the slot this call held; quarantined_any then stops every slot of the profile.
        if uncertain:
            store.quarantine(engine, key, owner)
        else:
            store.release(engine, key, owner)
        store.release(engine, shot_key, owner)  # the next shot then sees any quarantine and fails at once


def aggregate(engine, round_id):
    with Session(engine, expire_on_commit=False) as s:
        round = s.get(ReviewRound, round_id)
        reviews = []
        citations = {}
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
                # Stored after the citation check: dropped findings may leave a REVISE review
                # without a material finding, which the verified contract accepts.
                reviews.append(
                    (
                        str(job.id),
                        VerifiedReviewResult.model_validate_json(attempt.result_json),
                    )
                )
                check = attempt_citations(attempt)
                if check:
                    citations[str(job.id)] = check
        report = consolidate(
            reviews, round.expected_jobs, json.loads(round.packet_json), citations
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


class ProposalGone(Exception):
    """The panel's proposal was deleted under the worker; its panel rows went with it (WS15 cascade)."""


def _evidence(packet) -> list:
    """What the reviewers read beside the document and its prices: the discovery, the transcripts, the brief, the
    campaigns and the client. The rendered proposal and the calculator's figures are left out: they change with every
    saved price."""
    return sorted((d["document_id"], d["sha256"]) for d in packet.get("documents") or []
                  if d["document_id"] != "proposal" and d["kind"] != "calculator")


def reviewed_text(session, panel):
    """The newest draft when its text is still the one the panel reviewed: the reviewed draft itself, or one that came
    from it by changes of Pricing alone (a person saved prices or terms while the review ran). None when anything else
    was written since."""
    latest = _latest_writer_run(session, panel.proposal_id)
    if latest is None:
        return None
    if latest.id == panel.base_run_id or any(d.id == panel.base_run_id for d in drafts_before_prices(session, latest)):
        return latest
    return None


def unchanged(session, panel):
    """Whether the master revision still fits: the text is the reviewed one, and so is what the reviewers read beside it.
    Prices, terms and the lines of the quote may have changed (17-54): the revision never writes Pricing, and finish()
    puts it in with the prices as they are then."""
    proposal = session.get(Proposal, panel.proposal_id)
    if proposal is None:
        raise ProposalGone(str(panel.proposal_id))
    if reviewed_text(session, panel) is None:
        return False
    base = session.get(AgentRun, panel.base_run_id)
    packet = build_packet(
        session, proposal, json.loads(base.output_json), str(base.id)
    )
    if packet["content_sha256"] == panel.baseline_hash:
        return True
    round = first_round(session, panel.id)
    return round is not None and _evidence(packet) == _evidence(json.loads(round.packet_json))


# revision_status: the revision is ready and waits for a press, because a file was made while the review ran or the
# proposal left (sent, accepted) meanwhile
HELD = "held"


def exported_since(session, panel) -> bool:
    """Whether a person made a file of this proposal after the reviewed draft was written. Then the revision is not put
    in by itself: the client may already have that file."""
    from app.models.document import GeneratedDocument

    base = session.get(AgentRun, panel.base_run_id)
    return base is not None and session.exec(
        select(GeneratedDocument.id).where(GeneratedDocument.proposal_id == panel.proposal_id,
                                           GeneratedDocument.created_at >= base.created_at)
    ).first() is not None


def with_prices_now(candidate_json, reviewed_json, latest) -> str:
    """The revision's text with the prices of the newest draft. `latest` came from the reviewed draft by changes of
    Pricing alone, so whatever it holds that the reviewed draft did not is a price a person saved since (the Pricing
    text, the cost model, what is computed from them); the revision changed none of those."""
    candidate, reviewed, newest = json.loads(candidate_json), json.loads(reviewed_json), json.loads(latest.output_json)
    for key in set(reviewed) | set(newest):
        if reviewed.get(key) != newest.get(key):
            if key in newest:
                candidate[key] = newest[key]
            else:
                candidate.pop(key, None)
    return canonical(candidate)


CHANGED_DURING_REVIEW = (
    "Proposal or evidence changed during review; no master revision was applied."
)
CHANGED_DURING_REVISION = "Proposal or evidence changed during the master revision; the current draft was not replaced."
NO_VALID_REVIEWS = "No valid reviews completed; the draft was not revised and stays final."
TIME_LIMIT_BEFORE_REVISION = (
    "Review time limit reached before the master revision; the reviewed draft stays final."
)
CANCELLED_DURING_REVISION = (
    "Cancelled by the owner before the writer answered; the reviewed draft stays final."
)
# How often the worker re-checks Cancel and its lease while waiting for the writer.
REVISION_POLL_SECONDS = 2.0
TIME_EXHAUSTED = "Review time or token budget was exhausted; results reflect the reviews that completed."
TIME_EXHAUSTED_NO_REVIEWS = (
    "Review time or token budget was exhausted before any review completed; the draft was not "
    "revised and stays final. A review can be started again for this draft."
)


def round_correction(session, round_id):
    return session.exec(
        select(ReviewCorrection).where(ReviewCorrection.round_id == round_id)
    ).first()


def _revision_run(s, panel, round, correction):
    """The finalized master-revision AgentRun (unsaved). Raw dict output; no draft round-trip. Where a person saved
    prices while the review ran, its Pricing is theirs, never the older one the reviewers read."""
    latest = reviewed_text(s, panel)
    output = correction.candidate_json
    if latest is not None and latest.id != panel.base_run_id:
        output = with_prices_now(output, round.draft_json, latest)
    return finalized_run(
        s,
        panel,
        revision_module.load_record(correction),
        output,
        panel.base_run_id,
        {"review_round": round.number},
    )


NOT_WAITING = "This review has no changes that wait for you."
TEXT_CHANGED = "The text was changed after the review, so its changes no longer fit. Read them in the review, and make the ones you want by hand."


def use_held_revision(session, panel):
    """A person pressed "Use them": the revision that waited becomes the newest draft, with the prices as they are now.
    One writer at a time: the draft lock is held from the check to the caller's commit."""
    lock_proposal_drafts(session, panel.proposal_id)
    session.refresh(panel)
    round = first_round(session, panel.id)
    correction = round_correction(session, round.id) if round else None
    if panel.status != "completed" or panel.revision_status != HELD or not correction or not correction.candidate_json:
        raise ValueError(NOT_WAITING)
    # Read again under the lock: a proposal that left (sent, accepted) keeps the text the client has.
    if not is_draft(session.get(Proposal, panel.proposal_id, populate_existing=True)):
        raise ValueError(SENT_LOCK)
    if not unchanged(session, panel):
        raise ValueError(TEXT_CHANGED)
    run = _revision_run(session, panel, round, correction)
    session.add(run)
    session.flush()
    panel.selected_run_id = run.id
    panel.revision_status = "applied"
    session.add(panel)
    editor.try_enqueue(session, panel.proposal_id, reason="review_terminal")
    return run


def finalized_run(s, panel, record, output_json, base_run_id, markers):
    """A panel's finalized writer AgentRun (unsaved): the master revision's or an owner-answer
    pass's. Its input is the origin run's (else the base run's) without review markers, the
    record's resting status and fields, and the panel lineage plus `markers`."""
    base = s.get(AgentRun, base_run_id)
    origin = None
    if record.get("origin_run_id"):
        try:
            origin = s.get(AgentRun, UUID(record["origin_run_id"]))
        except (TypeError, ValueError):
            origin = None
    source = origin or base
    payload = _without_review_markers(_loads_dict(source.input_json))
    if "status" in payload:
        payload["status"] = record.get("resting_status", "completed")
    payload.update(record.get("resting_fields") or {})
    payload.update(
        {
            "adversarial_panel_id": str(panel.id),
            "master_revision_of": str(panel.base_run_id),
            **markers,
            "revision": record.get("counts") or revision_module.empty_counts(),
        }
    )
    return AgentRun(
        proposal_id=panel.proposal_id,
        agent_name="proposal_writer",
        output_json=output_json,
        input_json=canonical(payload),
        model_used=record.get("model_used") or base.model_used,
        status=record.get("resting_status") or "completed",
        error_message=record.get("resting_error"),
    )


def finish(engine, panel_id, error=None):
    """Settle the panel. The master revision (if any) becomes the latest writer run in this
    same transaction, and only while the reviewed draft is still current."""
    with Session(engine, expire_on_commit=False) as s:
        panel = s.get(ReviewPanel, panel_id)
        round = first_round(s, panel_id)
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
        correction = round_correction(s, round.id) if round else None
        record = revision_module.load_record(correction)
        panel.usage_complete = all(a.tokens_used is not None for a in attempts)
        if correction and (
            correction.tokens_used is None or record.get("usage", {}).get("estimated", True)
        ):
            panel.usage_complete = False  # Writer usage is estimated, not measured.
        panel.tokens_used = (
            sum(a.tokens_used or 0 for a in attempts)
            + ((correction.tokens_used or 0) if correction else 0)
            if panel.usage_complete
            else None
        )
        reviewed = bool(round and round.status == "completed")
        report = json.loads(round.report_json) if reviewed else {}
        panel.error = error
        # Round-1 verdict and score are informational only; they never set any run status.
        panel.verdict = round.verdict if reviewed else "BLOCKED"
        panel.selected_round_id = round.id if reviewed else None
        cfg = PanelConfig.model_validate_json(panel.config_json)
        exhausted = (
            elapsed(panel) >= cfg.max_duration_seconds
            or panel.reserved_tokens > cfg.token_budget
        )
        if exhausted and not panel.error and not report.get("coverage_complete", False):
            panel.error = (
                TIME_EXHAUSTED
                if report.get("valid_reviews")
                else TIME_EXHAUSTED_NO_REVIEWS
            )
        if panel.cancel_requested:
            panel.status = "cancelled"
        elif not report.get("valid_reviews"):
            panel.status = "failed"
            panel.error = panel.error or NO_VALID_REVIEWS
        else:
            panel.status = "completed"
        if (
            record  # Legacy prose corrections are never saved as a master revision.
            and correction.status == "completed"
            and correction.candidate_json
            and not panel.cancel_requested
        ):
            changed = canonical(json.loads(correction.candidate_json)) != canonical(
                json.loads(round.draft_json)
            )
            if changed:
                # Hold the per-proposal draft lock from the check to the commit, so an owner
                # edit saved meanwhile is ordered after the revision instead of hidden by it.
                lock_proposal_drafts(s, panel.proposal_id)
            fits = changed and unchanged(s, panel)
            if not changed:
                panel.revision_status = "no_applicable_changes"
            elif fits and (exported_since(s, panel) or not is_draft(s.get(Proposal, panel.proposal_id))):
                # A file was made while the review ran, or the proposal left meanwhile (marked as sent with no file,
                # accepted): nothing a person exported or sent is replaced without a press. The revision stays with
                # the panel, and the page offers it ("See them", "Use them"); a sent proposal goes back to Draft first.
                panel.revision_status = HELD
            elif fits:
                run = _revision_run(s, panel, round, correction)
                s.add(run)
                s.flush()
                panel.selected_run_id = run.id
                panel.revision_status = "applied"
            else:
                panel.revision_status = "failed"
                panel.error = CHANGED_DURING_REVISION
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
        # The kit follows the draft that is final now (the master revision or the reviewed draft), in this same transaction, so
        # a status poll that sees the panel terminal also sees the queued job.
        editor.try_enqueue(s, panel.proposal_id, reason="review_terminal")
        applied = panel.revision_status == "applied"
        proposal = s.get(Proposal, panel.proposal_id) if applied else None
        s.commit()
    if proposal is not None:
        # FB-32: the master revision is the final draft now (committed); its preview is rendered in the background.
        from app.services import preview_cache

        preview_cache.warm(proposal.organization_id, proposal.id)


def _set_revision_status(engine, panel_id, status):
    with Session(engine, expire_on_commit=False) as s:
        panel = s.get(ReviewPanel, panel_id)
        panel.revision_status = status
        s.add(panel)
        s.commit()


def revision_timeout(cfg, panel, prepared):
    """How long the worker waits for the writer: the configured revision timeout, never past
    the panel's remaining time, and never past the writer transport's own timeout (a Hermes
    writer call gives up after HERMES_TIMEOUT_SECONDS)."""
    limits = [
        float(cfg.revision_timeout_seconds),
        max(1.0, cfg.max_duration_seconds - elapsed(panel)),
    ]
    if prepared.transport_timeout:
        limits.append(float(prepared.transport_timeout))
    return min(limits)


def audit_timeout(cfg, panel, prepared):
    """Round 7 (A4): how long the worker waits for the commitment auditor: the configured revision
    timeout and the writer transport's own timeout, never past the panel's remaining time (no
    floor: with no time left the audit is unavailable and nothing is saved)."""
    limits = [
        float(cfg.revision_timeout_seconds),
        float(cfg.max_duration_seconds) - elapsed(panel),
    ]
    if prepared.transport_timeout:
        limits.append(float(prepared.transport_timeout))
    return min(limits)


def _cancel_requested(engine, panel_id):
    with Session(engine) as s:
        panel = s.get(ReviewPanel, panel_id)
        return bool(panel is None or panel.cancel_requested)


def _call_waiting(
    engine, panel_id, call, timeout, lease_lost, name, attribute: dict | None = None, cancelled=None
):
    """Run one network call (writer or auditor) on a daemon thread and wait for it in short
    slices: (ok, value or "<exception class>: <redacted message, at most 300 characters>"), or
    "timeout", "cancelled" or "lease_lost".

    attribute (caller plus ids) is the ledger attribution of the call. It is set inside the thread:
    a ContextVar set around this function would not reach it. The thread runs in a copy of the
    caller's context, so the export identity the caller bound (the proposal's signature and
    persona) is the one the call reads. `cancelled()` says whether to stop waiting; by default
    the panel's Cancel (an owner-answer pass has none and passes its own)."""
    outcome = queue.Queue(maxsize=1)
    context = contextvars.copy_context()

    def run():
        try:
            with llm_ledger.attribution(**attribute) if attribute else nullcontext():
                value = call()
            outcome.put((True, value))
        except Exception as exc:
            # The reason, not only the class: a preflight refusal must say why the writer refused.
            outcome.put((False, f"{type(exc).__name__}: {hermes_client.redact(str(exc))[:300]}"))

    threading.Thread(target=context.run, args=(run,), daemon=True, name=name).start()
    return _await_writer(engine, panel_id, outcome, timeout, lease_lost, cancelled)


def _await_writer(engine, panel_id, outcome, timeout, lease_lost, cancelled=None):
    """Wait for the writer in short slices so Cancel and a lost lease take effect promptly.

    Returns the writer's (ok, value), or "timeout", "cancelled" or "lease_lost"."""
    if cancelled is None:
        def cancelled():
            return _cancel_requested(engine, panel_id)
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        try:
            return outcome.get(timeout=min(REVISION_POLL_SECONDS, remaining))
        except queue.Empty:
            if lease_lost.is_set():
                return "lease_lost"
            if cancelled():
                return "cancelled"


def _measure_revision_usage(panel_id, result, audited):
    """Replace the revision's estimated usage with the gateway's (WS14), only when every review.revision row (and,
    when the auditor was called, every review.audit row) of this panel has gateway usage. Otherwise the estimate
    stays, marked estimated. ReviewPanel.reserved_tokens is never reconciled from it (WS14 is observational)."""
    revision_tokens, revision_measured = llm_ledger.total_tokens(panel_id=panel_id, callers=("review.revision",))
    audit_tokens, audit_measured = (
        llm_ledger.total_tokens(panel_id=panel_id, callers=("review.audit",)) if audited else (0, True)
    )
    if revision_measured and audit_measured:
        tokens = revision_tokens + audit_tokens
        result.record["usage"] = {"tokens": tokens, "estimated": False, "method": "gateway_usage"}
        result.tokens_used = tokens


def master_revision(
    engine, panel_id, round_id, report, cfg, reviser, lease_lost, auditor=call_auditor
):
    """The single writer master revision. Returns the panel error to record, or None.

    The revision never re-reviews: its candidate is stored on the round's ReviewCorrection and
    finish() saves it as the finalized writer run. It runs under the identity of the panel's
    proposal, so the reviser signs and writes as that organization."""
    with Session(engine) as s:
        panel = s.get(ReviewPanel, panel_id)
        proposal_id = panel.proposal_id if panel is not None else None
    with bound_for_proposal(engine, proposal_id) if proposal_id is not None else nullcontext():
        return _master_revision(engine, panel_id, round_id, report, cfg, reviser, lease_lost, auditor)


def _master_revision(engine, panel_id, round_id, report, cfg, reviser, lease_lost, auditor):
    with Session(engine, expire_on_commit=False) as s:
        panel = s.get(ReviewPanel, panel_id)
        round = s.get(ReviewRound, round_id)
        if panel.cancel_requested or not report.get("valid_reviews"):
            return None  # finish() records the cancellation or the missing reviews.
        if not unchanged(s, panel):
            return CHANGED_DURING_REVIEW
        if not review_options(panel)["master_revision"]:
            panel.revision_status = "skipped"
            s.add(panel)
            s.commit()
            return None
        if not report.get("findings"):
            panel.revision_status = "not_needed"
            s.add(panel)
            s.commit()
            return None
        if elapsed(panel) >= cfg.max_duration_seconds:
            return TIME_LIMIT_BEFORE_REVISION
        existing = round_correction(s, round_id)
        if existing:
            if existing.status == "completed" and revision_module.load_record(existing):
                return None  # Completed before an interruption: finish() saves it.
            if existing.status == "running":
                existing.status = "failed"
                existing.error = "Interrupted before the writer answered; not replayed."
                existing.completed_at = now()
                s.add(existing)
            panel.revision_status = "failed"
            s.add(panel)
            s.commit()
            return "An interrupted master revision is retained for audit; automatic replay is disabled. The reviewed draft stays final."
        try:
            prepared = revision_module.prepare(s, panel, round, report)
        except Exception:
            logging.getLogger(__name__).exception("Master revision preparation failed")
            panel.revision_status = "failed"
            s.add(panel)
            s.commit()
            return "Master revision could not be prepared (writer configuration or context); the reviewed draft stays final."
        s.commit()
    if not reserve(engine, panel_id, prepared.reserve_tokens, cfg):
        _set_revision_status(engine, panel_id, "failed")
        return "Master revision token budget exhausted; the reviewed draft stays final."
    with Session(engine, expire_on_commit=False) as s:
        audit = ReviewCorrection(round_id=round_id)
        s.add(audit)
        panel = s.get(ReviewPanel, panel_id)
        panel.status = "revising"
        s.add(panel)
        s.commit()
        s.refresh(audit)
        audit_id = audit.id

    def cancelled():
        # The owner cancelled: stop waiting, keep the audit row, save nothing.
        with Session(engine, expire_on_commit=False) as s:
            audit = s.get(ReviewCorrection, audit_id)
            audit.completed_at = now()
            audit.status = "failed"
            audit.error = CANCELLED_DURING_REVISION
            s.add(audit)
            s.commit()

    timeout = revision_timeout(cfg, panel, prepared)
    failure = None
    result = None
    ids = {"proposal_id": panel.proposal_id, "panel_id": panel_id}
    waited = _call_waiting(
        engine, panel_id, lambda: reviser(prepared), timeout, lease_lost, "review-master-revision",
        attribute={"caller": "review.revision", **ids},
    )
    if waited == "lease_lost" or lease_lost.is_set():
        return None
    if waited == "cancelled":
        cancelled()
        return None
    try:
        if waited == "timeout":
            raise queue.Empty
        ok, value = waited
        if not ok:
            failure = f"the writer call failed ({value})"
        else:
            screened = revision_module.screen(prepared, value)
            # Round 6 (K4): the commitment auditor reads every authored sentence that passed the
            # deterministic guard. It fails closed: no answer, a timeout or an invalid answer
            # saves nothing.
            request = revision_module.audit_request(prepared, screened)
            audit = None
            if request is not None:
                # Round 7 (A4): the audit's wait counts against the panel's remaining time and its
                # prompt is reserved against the token budget before the call; either one
                # exhausted fails closed.
                wait = audit_timeout(cfg, panel, prepared)
                if wait <= 0:
                    raise revision_module.AuditUnavailable("panel time limit reached")
                if not reserve(engine, panel_id, request.reserve_tokens, cfg):
                    raise revision_module.AuditUnavailable("token budget exhausted")
                audited = _call_waiting(
                    engine,
                    panel_id,
                    lambda: auditor(prepared, request),
                    wait,
                    lease_lost,
                    "review-commitment-audit",
                    attribute={"caller": "review.audit", **ids},
                )
                if audited == "lease_lost" or lease_lost.is_set():
                    return None
                if audited == "cancelled":
                    cancelled()
                    return None
                if audited == "timeout" or not audited[0]:
                    raise revision_module.AuditUnavailable(str(audited))
                audit = audited[1]
            result = revision_module.conclude(prepared, screened, request, audit)
            _measure_revision_usage(panel_id, result, audited=request is not None)
    except queue.Empty:
        seconds = f"{timeout:.1f}".removesuffix(".0")
        failure = f"the writer did not answer within {seconds} seconds"
    except revision_module.AuditUnavailable:
        failure = revision_module.AUDIT_UNAVAILABLE
    except revision_module.ProtectedChange:
        failure = "the revision attempted a protected change"
    except Exception as exc:
        failure = f"the writer output was invalid ({type(exc).__name__})"
    with Session(engine, expire_on_commit=False) as s:
        audit = s.get(ReviewCorrection, audit_id)
        panel = s.get(ReviewPanel, panel_id)
        audit.completed_at = now()
        if failure:
            audit.status = "failed"
            audit.error = "Master revision failed: " + failure + "."
            panel.revision_status = "failed"
        else:
            audit.status = "completed"
            audit.candidate_json = canonical(result.candidate)
            audit.correction_json = canonical(result.record)
            audit.tokens_used = result.tokens_used
        s.add(audit)
        s.add(panel)
        s.commit()
    if failure:
        return "Master revision failed: " + failure + "; the reviewed draft stays final."
    return None


def process_panel(
    engine, panel_id, transport_factory=HermesTransport, reviser=call_writer, auditor=call_auditor
):
    """One review round (16 reviewers x shots), then at most one writer master revision.

    There is no loop and no second round, ever. Every Hermes call of the panel goes to its proposal owner's runtime
    in runtime-gateway mode (staging 04): the transport captures the binding for its pool threads, and the master
    revision runs in _call_waiting, which copies the context."""
    from app.services import runtime_resolver

    with Session(engine) as s:
        panel = s.get(ReviewPanel, panel_id)
        proposal_id = panel.proposal_id if panel else None
    if proposal_id is None:
        return _process_panel(engine, panel_id, transport_factory, reviser, auditor)
    with runtime_resolver.bind_proposal(proposal_id):
        return _process_panel(engine, panel_id, transport_factory, reviser, auditor)


def _process_panel(engine, panel_id, transport_factory, reviser, auditor):
    owner = str(uuid4())
    key = "panel:" + str(panel_id)
    panel_started = time.perf_counter()
    with Session(engine, expire_on_commit=False) as s:
        panel = s.get(ReviewPanel, panel_id)
        if not panel or panel.status not in ACTIVE:
            return
        cfg = PanelConfig.model_validate_json(panel.config_json)
    # Short renewable coordinator claim; profile claims outlive their hard HTTP deadlines.
    if not store.acquire(engine, key, owner, 60):
        return
    with Session(engine) as s:
        # Read again under the claim: another worker may have settled the panel between the read above and the claim, and
        # a settled panel must never be set running again (spec B2: the same panel is never processed twice).
        current = s.get(ReviewPanel, panel_id)
        settled = not current or current.status not in ACTIVE
    if settled:
        store.release(engine, key, owner)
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
    finish_error = None
    try:
        transport = transport_factory(cfg)
        with Session(engine, expire_on_commit=False) as s:
            panel = s.get(ReviewPanel, panel_id)
            panel.status = "running"
            if panel.started_at is None:
                panel.started_at = now()  # The time budget starts here, not at creation.
            s.add(panel)
            s.commit()
        review = True
        with Session(engine, expire_on_commit=False) as s:
            panel = s.get(ReviewPanel, panel_id)
            round = first_round(s, panel_id)
            round_id = round.id
            jobs = list(
                s.exec(
                    select(ReviewJob)
                    .where(ReviewJob.round_id == round_id)
                    .order_by(ReviewJob.dispatch_order)
                ).all()
            )
            if stopped(panel, cfg):
                review = False
            elif not unchanged(s, panel):
                finish_error = CHANGED_DURING_REVIEW
                review = False
            else:
                proposal = s.get(Proposal, panel.proposal_id)
                organization_id = proposal.organization_id if proposal else None
                live = store.config(s, organization_id)
                if not store.has_stored_config(s, organization_id):
                    # No configuration of its own: this panel was admitted under the platform default, which follows the
                    # workspace's plan and the platform setting. A change of either (a downgrade, the setting switched
                    # off) is judged at the next request; the review already admitted finishes (BILL-12).
                    live = cfg
                if not live.enabled or live.reviewers != cfg.reviewers:
                    finish_error = (
                        "Reviewer registry changed or was disabled during the panel."
                    )
                    review = False
        if lease_lost.is_set():
            return
        if review:
            preflight_failed = False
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
                    preflight_failed = True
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
                    finish_error = "Required reviewer preflight failed; no review was completed and the draft stays final."
                else:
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
            if lease_lost.is_set():
                return
            report = aggregate(engine, round_id)
            if not preflight_failed:
                finish_error = master_revision(
                    engine, panel_id, round_id, report, cfg, reviser, lease_lost, auditor
                )
        if not lease_lost.is_set():
            finish(engine, panel_id, finish_error)
            _log_panel_timing(engine, panel_id, panel_started)
    except ParserBusy:
        # Rebuilding the packet may need a logo decoder slot. Keep the durable panel active
        # for the next worker poll, with the original deadline and completed jobs intact.
        LOG.info("Review panel %s waiting for a document parser slot", panel_id)
        return
    except Exception as exc:
        if isinstance(exc, ProposalGone) or _panel_gone(engine, panel_id):
            # The proposal was deleted under the step and its panel went with it: nothing is left to settle.
            LOG.info("Review panel %s stopped: its proposal was deleted (%s)", panel_id, type(exc).__name__)
            return
        if not lease_lost.is_set():
            finish(
                engine,
                panel_id,
                "Panel execution stopped unexpectedly; partial results retained. The draft was not revised.",
            )
        raise
    finally:
        heartbeat_stop.set()
        store.release(engine, key, owner)


def _panel_gone(engine, panel_id) -> bool:
    """Whether the panel row is gone; an unreadable database says no, so the original error still settles and raises."""
    try:
        with Session(engine) as s:
            return s.get(ReviewPanel, panel_id) is None
    except Exception:
        return False


def process_pass(engine, pass_id, writer=call_answers_writer, auditor=call_auditor):
    """One queued owner-answer pass under its proposal's lease ("answers:<proposal_id>", 60 s,
    renewed by a heartbeat as for panels)."""
    from app.services.adversarial import answers

    with Session(engine, expire_on_commit=False) as s:
        item = s.get(ReviewAnswerPass, pass_id)
        if not item or item.status != "queued":
            return
        key = answers.lease_key(item.proposal_id)
        proposal_id = item.proposal_id
    owner = str(uuid4())
    if not store.acquire(engine, key, owner, answers.LEASE_SECONDS):
        return
    heartbeat_stop = threading.Event()
    lease_lost = threading.Event()

    def heartbeat():
        while not heartbeat_stop.wait(15):
            try:
                if not store.renew(engine, key, owner, answers.LEASE_SECONDS):
                    lease_lost.set()
                    return
            except Exception:
                lease_lost.set()
                return

    threading.Thread(target=heartbeat, daemon=True, name="answer-pass-heartbeat").start()
    try:
        # The writer signs and writes as the proposal's organization.
        with bound_for_proposal(engine, proposal_id):
            answers.run_pass(engine, pass_id, writer, auditor, lease_lost=lease_lost)
    finally:
        heartbeat_stop.set()
        store.release(engine, key, owner)


def process_passes(engine, stop_event=None, writer=call_answers_writer, auditor=call_auditor):
    """Settle interrupted passes (Ruling L) and expired queued ones, then run the queued ones,
    oldest first."""
    from app.services.adversarial import answers

    answers.settle_interrupted(engine)
    answers.settle_expired(engine)
    with Session(engine, expire_on_commit=False) as s:
        rows = list(
            s.exec(
                select(ReviewAnswerPass.id, ReviewAnswerPass.proposal_id)
                .where(ReviewAnswerPass.status == "queued")
                .order_by(ReviewAnswerPass.created_at)
            ).all()
        )
        busy = editor.kit_running_proposals(s)  # a pass waits for its proposal's running kit, as a panel does
    for pass_id, proposal_id in rows:
        if stop_event is not None and stop_event.is_set():
            return
        if proposal_id in busy:
            continue
        process_pass(engine, pass_id, writer, auditor)


def _start_daemon(fn, *args) -> Future:
    """Run fn(*args) on a daemon thread and answer its Future. Daemon, so interpreter exit (a container stop) never joins
    a running panel; an interrupted panel is left to its leases, as a restart leaves it."""
    future = Future()

    def run():
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(fn(*args))
        except BaseException as exc:
            future.set_exception(exc)

    threading.Thread(target=run, daemon=True, name="review-panel").start()
    return future


def _pass_queued(engine) -> bool:
    """Whether any owner-answer pass is queued (the rows process_passes selects), as one cheap existence query."""
    with Session(engine) as s:
        return s.exec(
            select(ReviewAnswerPass.id).where(ReviewAnswerPass.status == "queued").limit(1)
        ).first() is not None


def _rotation_pending() -> bool:
    from app.services import model_rotation

    return model_rotation.rotation_pending()


def _intake_held(engine) -> bool:
    """Spine holds Proposer intake before it restarts the shared Hermes hops (10-20): start no panel or pass."""
    from app.services import intake_hold

    return intake_hold.held_engine(engine)


def run_worker(
    engine,
    stop_event,
    *,
    transport_factory=HermesTransport,
    reviser=call_writer,
    auditor=call_auditor,
    answer_writer=call_answers_writer,
    poll_seconds=2,
):
    """The review loop: dispatch new reviews, keep up to pipeline_concurrency panels running at once (oldest first), and
    run owner-answer passes (a queued pass takes a freed slot ahead of the next queued panel). Layout kits run on their own thread (editor.run_layout_worker).

    The loop only starts panels; each runs on a daemon thread under its coordinator lease "panel:<id>", which keeps a
    panel to one worker across loops and processes. A panel is not started while its proposal's layout kit is running,
    so one proposal never has two of write, review, revision and kit at once."""
    from app.services.adversarial.dispatch import dispatch_pending

    from app.services import model_rotation

    cap = pipeline_cap()
    in_progress = {}  # panel id -> Future
    from app.services import intake_hold

    hold = model_rotation.HoldLog(LOG, "review worker")
    gate = intake_hold.HoldLog(LOG, "review worker")
    while not stop_event.is_set():
        try:
            # Reap first, so a slot a panel just freed is used in this iteration.
            for panel_id, future in list(in_progress.items()):
                if future.done():
                    del in_progress[panel_id]
                    error = future.exception()
                    if error is not None:
                        LOG.error("Review panel %s stopped with an error; durable work retained", panel_id,
                                  exc_info=error)
            dispatch_pending(engine)
            if hold.update(_rotation_pending()) or gate.update(_intake_held(engine)):
                # A queued model rotation: start nothing new until the host has applied it (spec B5), so no panel or
                # pass begins on one model and ends on the next. Running panels finish; the host waits for them.
                # The same while spine holds Proposer intake for a gateway restart (10-20).
                stop_event.wait(poll_seconds)
                continue
            # A queued owner-answer pass takes a freed slot before the next queued panel, so a panel backlog never
            # starves it into expiry (answers.settle_expired). It runs in this loop thread while fewer than cap panels
            # are in progress; panels then start only with the slots that remain. At cap 1 that keeps the loop
            # sequential: the pass runs between two panels, never beside one.
            if len(in_progress) < cap and not stop_event.is_set() and _pass_queued(engine):
                process_passes(engine, stop_event, answer_writer, auditor)
            with Session(engine, expire_on_commit=False) as s:
                rows = list(
                    s.exec(
                        select(ReviewPanel.id, ReviewPanel.proposal_id)
                        .where(ReviewPanel.status.in_(ACTIVE))
                        .order_by(ReviewPanel.created_at)
                    ).all()
                )
                busy = editor.kit_running_proposals(s)
                # A panel another worker holds is skipped, so it never takes this loop's place ahead of the next panel.
                held = store.held_keys(s, ["panel:" + str(panel_id) for panel_id, _ in rows])
            for panel_id, proposal_id in rows:
                if stop_event.is_set():
                    return
                if len(in_progress) >= cap:
                    break
                if panel_id in in_progress or proposal_id in busy or "panel:" + str(panel_id) in held:
                    continue
                in_progress[panel_id] = _start_daemon(
                    process_panel, engine, panel_id, transport_factory, reviser, auditor
                )
            # Owner-answer passes run in this loop thread and count against the cap: one runs only while fewer than
            # cap panels are in progress, and no panel starts while it runs (the loop is busy). At cap 1 a pass never
            # overlaps a panel, as when panels ran one after another. This call also settles interrupted and expired
            # passes each loop, and runs a pass queued while the panels above were being started.
            if len(in_progress) < cap and not stop_event.is_set():
                process_passes(engine, stop_event, answer_writer, auditor)
        except Exception:
            # DB outage or incomplete startup migration: queued work remains durable.
            LOG.exception("Adversarial worker iteration failed; durable work retained")
        stop_event.wait(poll_seconds)
