"""Background writes and the pipeline cap (spec B1).

Proposal writes and planning-document generation queue a WriteJob and answer 202 at once; the caller polls
``GET …/agents/write-jobs/{id}``. The write worker claims the oldest queued job while fewer than
``settings.pipeline_concurrency`` jobs are running and runs each in a daemon thread of its own. One job runs at a time
per member (the signed-in member who queued it, WriteJob.membership_id): a member's second write stays queued until
their first has settled, and the other members' jobs are claimed past it.

The plan adds two terms, stamped on the job when it is queued (alembic 0037; generation_usage.queue_terms). ``priority``
(Founder 1, every other plan 0) orders the claim: highest first, then oldest, then lowest id, so priority only reorders
jobs that are waiting. ``org_concurrency`` (Sales Rep and Founder 1) is how many generations of the job's workspace may
run at once: a job whose workspace is at its limit stays queued and the claim goes past it, so one workspace's backlog
never holds up another's. A synchronous write counts against the workspace as a running one (its reservation) and is
itself refused, 409 ``generation_in_progress``, while the workspace is at its limit
(generation_usage.check with ``refuse_busy``). The running count is derived from the rows, so a failed, recovered or
reaped job, or a reservation past RESERVATION_TTL, frees the workspace without any bookkeeping.

The synchronous routes and the job run the same body: ``prepare`` (the kind-specific request and immutable snapshot,
saving write-from-input notes only for that legacy kind, then, on the background path only, running the offering's
unattended planning chain, see app.services.offering_planning_chain) then ``call_writer``; ``run_write`` is the two
together. A write survives a client disconnect. A backend restart cannot finish a write, so at startup
``recover_interrupted`` settles every running job by its recorded writer run: completed if the run completed, failed
with the run's error if it failed, otherwise failed (with the run while that is still running) with one message asking
for the write again. Queued jobs wait for the worker.

Every stored error is redacted (hermes_client.redact); payloads, prompts and model output never reach a log line.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select as sql_select, text, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.models import AgentRun, Proposal, QARecord
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.models import write_job as write_job_model
from app.models.write_job import ACTIVE, RESERVATION_TTL, RESERVED, WRITE_KINDS, WriteJob, occupies_a_slot
from app.schemas.planning_document import PlanningGenerateRequest
from app.schemas.proposal_writer import ProposalWriterInputRequest, ProposalWriterRequest
from app.services import defaults_snapshot, engine_pricing, generation_usage, llm_ledger, proposal_writer_service
from app.services.offering_letter import offering_letter_structure
from app.services.hermes_client import redact
from app.services.import_service import strip_nul_bytes
from app.services.proposal_definition import DefinitionInput

LOGGER = logging.getLogger("app.agents")  # the route's logger: the shared body logs as the route always has
LOG = logging.getLogger(__name__)

INTERRUPTED = "Interrupted by a restart; submit the write again"  # startup recovery only
STOPPED = "The write stopped unexpectedly; submit the write again"  # a job thread that ended without settling
BUSY = "a write is already queued or running for this proposal"
SNAPSHOT_NOT_FOUND = "Definition snapshot not found"
# pg_advisory_xact_lock key that serializes claims across processes, so the running count a claim reads is current.
CLAIM_LOCK_KEY = write_job_model.CLAIM_LOCK_KEY  # defined in models.write_job; shared with generation_usage


class WriteBusy(Exception):
    """The proposal already has a queued or running write (HTTP 409)."""

    def __init__(self) -> None:
        super().__init__(BUSY)


class SnapshotNotFound(Exception):
    """The write names a definition snapshot that is not this proposal's (HTTP 404)."""

    def __init__(self) -> None:
        super().__init__(SNAPSHOT_NOT_FOUND)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- the shared body ----------------------------------------------------------------------------------------------

class Prepared(tuple):
    """(writer request, definition) for one write; a write-from-input also carries its planning chain's result."""

    planning_chain: Any = None

    def __new__(cls, request: ProposalWriterRequest | PlanningGenerateRequest | None,
                definition: DefinitionInput | None, planning_chain: Any = None) -> "Prepared":
        item = super().__new__(cls, (request, definition))
        item.planning_chain = planning_chain
        return item


WritePayload = dict | ProposalWriterRequest | PlanningGenerateRequest | None


def snapshot_definition(session: Session, proposal_id: UUID, snapshot_id: UUID) -> DefinitionInput:
    snapshot = session.get(ProposalDefinitionSnapshot, snapshot_id)
    if snapshot is None or snapshot.proposal_id != proposal_id:
        raise SnapshotNotFound()
    return DefinitionInput(snapshot.id, snapshot.text)


def prepare(session: Session, proposal_id: UUID, kind: str, payload: WritePayload, *,
            background: bool = False) -> Prepared:
    """The writer request (and snapshot, if any) for one write. write-from-input also saves its notes here (free text
    only), and on the background (queued) path only runs the offering's planning chain, for a free-text and a brief
    (snapshot) write alike; a synchronous request skips it ("sync_request")."""
    if kind == "write_proposal":
        if payload is None or isinstance(payload, ProposalWriterRequest):
            request = payload
        else:
            request = ProposalWriterRequest.model_validate(payload) if payload else None
        _refuse_ignored_rate(session, proposal_id, request)
        return _with_offering_structure(session, proposal_id, request), None
    if kind == "planning_documents":
        request = (payload if isinstance(payload, PlanningGenerateRequest)
                   else PlanningGenerateRequest.model_validate(payload or {}))
        return request, snapshot_definition(session, proposal_id, request.definition_snapshot_id)
    if kind != "write_from_input":
        raise ValueError(f"unknown write kind {kind!r}")
    request = (payload if isinstance(payload, ProposalWriterInputRequest)
               else ProposalWriterInputRequest.model_validate(payload or {}))
    _refuse_ignored_rate(session, proposal_id, request)
    from app.services.proposal_writer_service import RC3_REQUEST_FIELDS

    writer_request = ProposalWriterRequest(
        **request.model_dump(include=set(RC3_REQUEST_FIELDS)),
        target_budget=request.target_budget,
        adversarial_constraints=request.adversarial_constraints,
        allow_research_plan=request.allow_research_plan,
        include_exhibits=request.include_exhibits,
        force_llm=request.force_llm,
        hermes_profile=request.hermes_profile,
        research_mode=request.research_mode,
        pricing_method=request.pricing_method,
        billing_rate_override=request.billing_rate_override,
        engagement_kind=request.engagement_kind,
        planning_tier=request.planning_tier,
        planning_billing=request.planning_billing,
        planning_scope_override=request.planning_scope_override,
    )

    from app.services.offering_planning_chain import ChainResult

    definition = None
    if request.definition_snapshot_id is not None:
        # Source-backed (brief) Generate (guide §7): the writer reads the immutable snapshot; meeting_notes is not
        # written. The chain follows the free-text rules below (Phase 12 OD-6) and generates from the snapshot.
        definition = snapshot_definition(session, proposal_id, request.definition_snapshot_id)
        proposal = session.get(Proposal, proposal_id)
        if proposal is not None and proposal.membership_id is not None:
            chain = ChainResult(status="skipped", reason="private_membership")
        elif background:
            _refuse_retired_variant(session, proposal, writer_request)
            chain = _planning_chain(session, proposal_id, writer_request, definition=definition)
            definition = _post_chain_brief_definition(session, proposal_id, chain, definition)
        else:
            chain = ChainResult(status="skipped", reason="sync_request")
    else:
        upsert_input_record(session, proposal_id, request.input_text)
        LOGGER.info("write_from_input.input_saved proposal_id=%s", proposal_id)
        proposal = session.get(Proposal, proposal_id)
        if proposal is not None and proposal.membership_id is not None:
            chain = ChainResult(status="skipped", reason="private_membership")
        elif background:
            _refuse_retired_variant(session, proposal, writer_request)
            chain = _planning_chain(session, proposal_id, writer_request)
            definition = _post_chain_definition(session, proposal_id, chain)
        else:
            chain = ChainResult(status="skipped", reason="sync_request")
    return Prepared(_with_offering_structure(session, proposal_id, writer_request), definition, chain)


def _refuse_ignored_rate(session: Session, proposal_id: UUID, request) -> None:
    """The routes answer this before anything is queued; a job asks again, for an offer chosen while it waited."""
    proposal = session.get(Proposal, proposal_id)
    if request is not None and proposal is not None:
        engine_pricing.refuse_ignored_rate(session, proposal, request.billing_rate_override)


def _refuse_retired_variant(session: Session, proposal: Proposal | None, writer_request: ProposalWriterRequest) -> None:
    """Before the planning chain spends anything: a redraft of a proposal with a retired-variant campaign is refused
    (the writer refuses it too). Planning requests stay allowed."""
    if proposal is None or proposal_writer_service._is_planning_request(writer_request):
        return
    from app.services.variants import registry

    registry.refuse_retired_variant(proposal_writer_service._proposal_campaigns(proposal))


def _planning_chain(session: Session, proposal_id: UUID, writer_request: ProposalWriterRequest,
                    definition: DefinitionInput | None = None):
    """The offering's unattended planning chain, after the notes are saved (and after the retired-variant refusal).
    It never raises; the writer's session is reloaded afterwards so the writer sees what the chain committed.
    ``definition`` (a brief write's snapshot) is what the chain generates from instead of the saved notes. The write's
    own billing rate goes along: at a rate of 0 the chain sets no price."""
    from app.core.config import get_settings
    from app.services.offering_planning_chain import run_planning_chain

    chain = run_planning_chain(session, proposal_id, budget_seconds=get_settings().offering_planning_budget_seconds,
                               definition=definition, billing_rate_override=writer_request.billing_rate_override)
    session.expire_all()
    LOGGER.info("write_from_input.planning_chain proposal_id=%s status=%s", proposal_id, chain.status)
    return chain


def _post_chain_definition(session: Session, proposal_id: UUID, chain) -> DefinitionInput | None:
    """Documents the chain reviewed are now proposal sources; the writer reads them, with the saved notes, from a
    snapshot built after the chain. Without any (no offering, skipped, gated, failed before review) the write stays the
    legacy notes-only write. A snapshot that can't be built never blocks the write."""
    if not chain.reviewed:
        return None
    from app.services.offering_planning_chain import input_definition

    try:
        return input_definition(session, proposal_id, include_smartform=False)
    except Exception as exc:
        session.rollback()
        LOGGER.warning("write_from_input.chain_definition_failed proposal_id=%s error=%s", proposal_id,
                       redact(str(exc)))
        return None


def _post_chain_brief_definition(session: Session, proposal_id: UUID, chain,
                                 supplied: DefinitionInput) -> DefinitionInput:
    """A brief write's writer input after the chain: once the chain reviewed documents (now selected sources the
    person's snapshot predates), a fresh snapshot of the interview answers and selected sources, never meeting_notes.
    Otherwise, or if that snapshot can't be built (logged; never blocks the write), the person's own snapshot."""
    if not chain.reviewed:
        return supplied
    from app.services import proposal_definition

    try:
        return proposal_definition.snapshot_current(session, proposal_id)
    except Exception as exc:
        session.rollback()
        LOGGER.warning("write_from_input.chain_definition_failed proposal_id=%s error=%s", proposal_id,
                       redact(str(exc)))
        return supplied


def _with_offering_structure(session: Session, proposal_id: UUID, request):
    """The proposal's offering supplies the letter structure only when the request has none and wants a short letter."""
    if request is None or request.letter_structure is not None or not request.short_upwork_summary:
        return request
    proposal = session.get(Proposal, proposal_id)
    structure = offering_letter_structure(session, proposal) if proposal is not None else None
    return request.model_copy(update={"letter_structure": structure}) if structure is not None else request


def call_writer(session: Session, proposal_id: UUID, prepared: Prepared, *, writer=None,
                on_run_created: Callable[[AgentRun], None] | None = None, reservation: UUID | None = None,
                requeue_on_interrupt: bool = False, at_write: dict | None = None) -> AgentRun:
    """Run the writer on a prepared request. ``writer`` is the route's own name for it, so a patch there applies.
    ``on_run_created`` (background writes only) gets the writer's running run as soon as it is saved. ``reservation``
    (synchronous writes only, ``reserve``) is released when the generation is recorded; the caller releases it
    otherwise. ``at_write`` is what ``enqueue`` kept of the choices when the write was sent.

    A proposal redraft (any request but planning documents) first refreshes the proposal's defaults snapshot to today's
    defaults; the previous snapshot goes back when the writer raises or its run is not a draft (spec 7.5)."""
    request, definition = prepared
    chain = getattr(prepared, "planning_chain", None)
    redraft = not isinstance(request, PlanningGenerateRequest)
    if not redraft:
        from app.services.planning_documents.generate import generate_documents

        writer = writer or generate_documents
    else:
        writer = writer or proposal_writer_service.run_proposal_writer
    kwargs: dict[str, Any] = {"definition": definition} if definition else {}
    created: list[UUID] = []
    if on_run_created is not None and chain is not None:
        def remember(run: AgentRun) -> None:
            created.append(run.id)
            on_run_created(run)

        kwargs["on_run_created"] = remember
    elif on_run_created is not None:
        kwargs["on_run_created"] = on_run_created
    if requeue_on_interrupt and redraft:  # a background job's first attempt (execute); never a synchronous write
        kwargs["requeue_on_interrupt"] = True
    if at_write is not None and redraft:  # {} means "nothing to keep", not "read the choices now"
        kwargs["at_write"] = at_write
    previous = defaults_snapshot.refresh_for_redraft(session, proposal_id) if redraft else None
    try:
        run = writer(session, proposal_id, request, **kwargs)
    except BaseException:
        if redraft:
            _restore_snapshot_safely(session, proposal_id, previous)
        if created:
            _record_chain_safely(session.get_bind(), created[0], chain)
        raise
    if redraft and run.status in defaults_snapshot.UNDRAFTED_STATUSES:
        defaults_snapshot.restore_snapshot(session, proposal_id, previous)
    if redraft:
        # One generation against the organization's plan, for a queued and a synchronous write alike; a run that
        # left no draft counts nothing (app.services.generation_usage).
        generation_usage.record(session.get_bind(), run, reservation=reservation)
    if chain is not None:
        _record_chain(session, run, chain)
    return run


def _restore_snapshot_safely(session: Session, proposal_id: UUID, previous: dict | None) -> None:
    """A redraft that raised puts the previous defaults snapshot back; never masks the writer's error."""
    try:
        session.rollback()
        defaults_snapshot.restore_snapshot(session, proposal_id, previous)
    except Exception:
        LOG.warning("write_job.defaults_snapshot_not_restored proposal=%s", proposal_id)


def _record_chain(session: Session, run: AgentRun, chain) -> None:
    """The planning chain's result under the writer run's input_json["planning_chain"], after the writer has recorded
    its own input (the writer rewrites input_json when it finishes)."""
    try:
        data = json.loads(run.input_json or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    run.input_json = json.dumps({**data, "planning_chain": chain.model_dump(mode="json")})
    session.add(run)
    session.commit()
    session.refresh(run)


def _record_chain_safely(bind, run_id: UUID, chain) -> None:
    """A failed writer's run still records the chain, in a session of its own; never masks the writer's error."""
    try:
        with Session(bind) as own:
            run = own.get(AgentRun, run_id)
            if run is not None:
                _record_chain(own, run, chain)
    except Exception:
        LOG.warning("write_job.planning_chain_not_recorded run=%s", run_id)


def run_write(session: Session, proposal_id: UUID, kind: str, payload: WritePayload,
              *, writer=None, on_run_created: Callable[[AgentRun], None] | None = None,
              background: bool = False, reservation: UUID | None = None,
              requeue_on_interrupt: bool = False) -> AgentRun:
    """One write, exactly as the synchronous route runs it (the route calls the same two steps). ``background`` is the
    queued job's call: only it runs the offering planning chain. ``requeue_on_interrupt`` (a job's first attempt) lets
    the writer raise proposal_writer_service.TransportRequeue for a call cut in transit instead of falling back."""
    return call_writer(session, proposal_id, prepare(session, proposal_id, kind, payload, background=background),
                       writer=writer, on_run_created=on_run_created, reservation=reservation,
                       requeue_on_interrupt=requeue_on_interrupt,
                       at_write=proposal_writer_service.kept_at_write(payload)
                       if background and isinstance(payload, dict) else None)  # only a queued job kept its choices


def upsert_input_record(session: Session, proposal_id: UUID, input_text: str) -> QARecord:
    input_text = strip_nul_bytes(input_text)
    record = session.exec(
        select(QARecord).where(QARecord.proposal_id == proposal_id, QARecord.question_key == "meeting_notes")
    ).first()
    if record is None:
        record = QARecord(
            proposal_id=proposal_id,
            section="discovery",
            question_key="meeting_notes",
            question="Meeting notes and requirements",
            answer=input_text,
            source="pasted-input",
        )
    else:
        record.answer = input_text
        record.source = "pasted-input"
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


def describe_error(exc: BaseException) -> str:
    """The route's error detail for a failed write, redacted; stored on a failed job."""
    if isinstance(exc, ValidationError):
        return f"Proposal writer failed: the model output did not match the draft schema: {redact(str(exc))}"
    if isinstance(exc, proposal_writer_service.WriterOutputError):
        return f"Proposal writer failed: {redact(str(exc))}"
    if isinstance(exc, (ValueError, SnapshotNotFound)):
        return redact(str(exc))
    return f"Proposal writer failed: {redact(str(exc))}"


# --- the queue ----------------------------------------------------------------------------------------------------

def payload_for(payload: Any) -> dict:
    """A route payload as the job stores it: only the fields the caller set, as JSON values."""
    if payload is None:
        return {}
    if isinstance(payload, dict):
        return payload
    return payload.model_dump(mode="json", exclude_unset=True)


def job_active(session: Session, proposal_id: UUID) -> bool:
    """Whether the proposal has a background write queued or running."""
    return session.exec(select(WriteJob.id).where(WriteJob.proposal_id == proposal_id,
                                                  WriteJob.status.in_(ACTIVE))).first() is not None


def writer_running(session: Session, proposal_id: UUID) -> bool:
    """Whether a proposal or planning-document writer run is active for the proposal."""
    return session.exec(select(AgentRun.id).where(
        AgentRun.proposal_id == proposal_id,
        AgentRun.agent_name.in_(("proposal_writer", "planning_documents")),
        AgentRun.status == "running",
    )).first() is not None


def reserve(session: Session, proposal_id: UUID, kind: str) -> UUID:
    """Hold a synchronous generation's place against the organization's plan while it runs (final review P2): a
    write_job row of status RESERVED, which generation_usage counts as in progress, committed in the caller's
    transaction, the one in which generation_usage.check took the organization's lock. So two requests cannot both
    pass the check for the last place. ``kind`` is a counted write kind or generation_usage.SECTION_KIND.

    The place is given back when the generation is recorded (generation_usage.record deletes it with the same commit)
    or ends without a draft (``release``, in the route's ``finally``). A reservation whose process died is not counted
    after RESERVATION_TTL and is deleted at a start after that (``drop_reservations``)."""
    job = WriteJob(proposal_id=proposal_id, kind=kind, status=RESERVED, payload_json="{}",
                   membership_id=session.info.get("membership_id"))
    session.add(job)
    session.commit()
    return job.id


def release(bind, reservation: UUID | None) -> None:
    """Give a reservation's place back, in a session of its own; nothing when it is None or already gone. Never raises
    (the place then expires): it runs in a ``finally`` and must not mask the generation's own answer."""
    if reservation is None:
        return
    try:
        with Session(bind) as session:
            session.execute(delete(WriteJob).where(WriteJob.id == reservation, WriteJob.status == RESERVED))
            session.commit()
    except Exception:
        LOG.exception("write_job.reservation_not_released reservation=%s; it expires after %s", reservation,
                      RESERVATION_TTL)


def drop_reservations(engine) -> int:
    """At startup: delete the reservations past RESERVATION_TTL, which no longer count. A live one may be another
    backend process's, still serving (an overlapping deploy): it is left to its own request or to expire. Returns the
    count."""
    stale = _now() - RESERVATION_TTL
    with Session(engine) as session:
        count = session.execute(
            delete(WriteJob).where(WriteJob.status == RESERVED, WriteJob.created_at < stale)).rowcount
        session.commit()
    if count:
        LOG.warning("write_job.reservations_dropped count=%d", count)
    return count


def refuse_sync_write(session: Session, proposal_id: UUID) -> None:
    """One writer at a time per proposal across both paths: a synchronous write raises WriteBusy while a background
    write for the proposal is queued or running."""
    if job_active(session, proposal_id):
        raise WriteBusy()


def enqueue(
    session: Session, proposal_id: UUID, kind: str, payload: dict, *, commit: bool = True
) -> WriteJob:
    """Queue one write. WriteBusy when the proposal already has one queued or running (the unique index backs this), or
    while a synchronous write for it is running. With ``commit=False``, add the job to the caller's transaction without
    flushing; the caller owns commit and rollback.

    The job records the member the session is held to (app.core.tenancy.scope, set for a signed-in member's request),
    which is who the one-at-a-time rule counts it against; a session held to no member records none.

    A proposal write is refused with generation_usage.GenerationLimitReached when it would go past a limit of the
    proposal's organization's plan: a new proposal past the month's proposals, a rewrite past the proposal's revisions,
    counting the writes already queued or running.

    The job is stamped with the plan's queue terms (generation_usage.queue_terms): its priority and how many generations
    of its workspace may run at once. Both come from the workspace's plan, so nothing in ``payload`` can set them.

    A write sent with a billing rate or a way of charging also keeps the choices as they are now
    (proposal_writer_service.choices_at_write): the owner may change them before the job runs."""
    if kind not in WRITE_KINDS:
        raise ValueError(f"unknown write kind {kind!r}")
    generation_usage.check(session, proposal_id, kind)
    if job_active(session, proposal_id) or writer_running(session, proposal_id):
        raise WriteBusy()
    rate, method = payload.get("billing_rate_override"), payload.get("pricing_method")
    if (rate is not None or method) and (proposal := session.get(Proposal, proposal_id)) is not None:
        payload = {**payload, **proposal_writer_service.choices_at_write(session, proposal, rate, method)}
    priority, org_concurrency = generation_usage.queue_terms(session, proposal_id)  # from the plan, never the request
    job = WriteJob(proposal_id=proposal_id, kind=kind, payload_json=json.dumps(payload), status="queued",
                   membership_id=session.info.get("membership_id"), priority=priority, org_concurrency=org_concurrency)
    session.add(job)
    if not commit:
        return job
    try:
        session.commit()
    except IntegrityError as exc:  # another request queued one between the check and this insert
        session.rollback()
        raise WriteBusy() from exc
    session.refresh(job)
    LOG.info("write_job.queued job=%s proposal_id=%s kind=%s", job.id, proposal_id, kind)
    return job


def claim_statement(cap: int, now: datetime, *, postgres: bool):
    """UPDATE the next claimable queued job to running, only while fewer than ``cap`` are running; RETURNING its id.

    The next job is the first by ``priority`` (highest first: Founder 1, every other plan 0), then ``created_at``, then
    ``id``, so jobs of one priority run in arrival order and the order is stable.

    Claimable: no job queued by the same member is running (each member has one write running at a time), and the
    job's workspace has fewer generations running than the job's ``org_concurrency``, its plan's one at a time. A
    generation running for the workspace is a running job of a proposal of the workspace or a synchronous full write's
    reservation (models.write_job.occupies_a_slot). A job that is not claimable is passed over, never waited for: a busy
    workspace's second job does not hold up the jobs of other workspaces behind it. A requeued job (its Hermes call was
    cut in transit, alembic 0038) is not claimable before its ``not_before``; it keeps its priority and created_at. A job with no member
    (WriteJob.membership_id) is limited by the cap and its workspace's limit alone, and a job with no
    ``org_concurrency`` (queued before 0037, or on a plan that sets none) by the cap and the member rule alone."""
    table, proposals = WriteJob.__table__, Proposal.__table__
    waiting, busy = table.alias("waiting"), table.alias("busy")
    waiting_proposal, busy_proposal = proposals.alias("waiting_proposal"), proposals.alias("busy_proposal")
    member_running = (sql_select(busy.c.id)
                      .where(busy.c.status == "running", busy.c.membership_id == waiting.c.membership_id)
                      .exists())
    workspace_running = (sql_select(func.count())
                         .select_from(busy.join(busy_proposal, busy_proposal.c.id == busy.c.proposal_id))
                         .where(busy_proposal.c.organization_id == waiting_proposal.c.organization_id,
                                occupies_a_slot(busy, now))
                         .scalar_subquery())
    workspace_free = or_(waiting.c.org_concurrency.is_(None), waiting_proposal.c.organization_id.is_(None),
                         workspace_running < waiting.c.org_concurrency)
    next_job = (sql_select(waiting.c.id)
                .select_from(waiting.outerjoin(waiting_proposal, waiting_proposal.c.id == waiting.c.proposal_id))
                .where(waiting.c.status == "queued", or_(waiting.c.membership_id.is_(None), ~member_running),
                       workspace_free, or_(waiting.c.not_before.is_(None), waiting.c.not_before <= now))
                .order_by(waiting.c.priority.desc(), waiting.c.created_at, waiting.c.id).limit(1))
    if postgres:
        next_job = next_job.with_for_update(skip_locked=True, of=waiting)
    running = sql_select(func.count()).select_from(table).where(table.c.status == "running").scalar_subquery()
    return (update(table)
            .where(table.c.id == next_job.scalar_subquery(), running < cap)
            .values(status="running", started_at=now)
            .returning(table.c.id))


def claim_next(engine, cap: int) -> UUID | None:
    """Atomically flip the next claimable queued job (claim_statement: highest priority, then oldest; its member has
    none running and its workspace is below its concurrency limit) to running while fewer than ``cap`` run. None when
    nothing is claimed.

    Nothing is claimed while a model rotation request waits for the host (spec B5): the host checks in-flight work once
    and then restarts the gateway, so a write claimed after that check would start on one model and finish on the next.
    enqueue still accepts the job; it stays queued and is claimed once the host has taken the request.

    One statement; on Postgres the transaction first takes an advisory lock, so two processes claiming at once can't
    both read a running count below the cap or the workspace's limit, and the next row is taken FOR UPDATE SKIP LOCKED.
    SQLite runs one writer at a time, so the single UPDATE is atomic there as it is.
    """
    if cap < 1:
        return None
    from app.services import intake_hold, model_rotation

    if model_rotation.rotation_pending() or intake_hold.held_engine(engine):  # a gateway restart is pending (10-20)
        return None
    postgres = engine.dialect.name == "postgresql"
    with engine.begin() as connection:
        if postgres:
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CLAIM_LOCK_KEY})
        row = connection.execute(claim_statement(cap, _now(), postgres=postgres)).first()
    return row[0] if row else None


FINISH_ATTEMPTS = 3
REQUEUE_DELAY = timedelta(seconds=60)  # a requeued job waits for the restart that cut its call (10-20)
FINISH_BACKOFF_SECONDS = (0.2, 0.5)


def _finish_once(engine, job_id: UUID, status: str, error: str | None, run_id: UUID | None) -> None:
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        if job is None or job.status != "running":  # deleted with its proposal, or already settled
            return
        job.status, job.error, job.finished_at = status, error, _now()
        if run_id is not None:
            job.agent_run_id = run_id
        session.add(job)
        session.commit()


def _finish(engine, job_id: UUID, status: str, *, error: str | None, run_id: UUID | None = None) -> None:
    """Settle a running job, retried briefly: a job left running would hold a cap slot until the worker reaps it."""
    for attempt in range(FINISH_ATTEMPTS):
        try:
            _finish_once(engine, job_id, status, error, run_id)
            return
        except Exception:
            if attempt == FINISH_ATTEMPTS - 1:
                raise
            LOG.warning("write_job.finish_retry job=%s attempt=%d", job_id, attempt + 1)
            time.sleep(FINISH_BACKOFF_SECONDS[min(attempt, len(FINISH_BACKOFF_SECONDS) - 1)])


def _requeue(engine, job_id: UUID) -> bool:
    """Put a running job whose Hermes call was cut in transit back in the queue, once: requeues 1, claimable again from
    now + REQUEUE_DELAY. Its priority, created_at and payload are kept. False when it is not running any more."""
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        if job is None or job.status != "running":
            return False
        job.status, job.started_at, job.error = "queued", None, None
        job.requeues = (job.requeues or 0) + 1
        job.not_before = _now() + REQUEUE_DELAY
        session.add(job)
        session.commit()
    return True


def _record_run(engine, job_id: UUID, run_id: UUID) -> None:
    """The writer's running run, on its job, committed at once in a short session of its own."""
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        if job is None:
            return
        job.agent_run_id = run_id
        session.add(job)
        session.commit()


def execute(engine, job_id: UUID) -> None:
    """Run one claimed job in a session of its own and record its writer run, status and redacted error.

    The writer run id is recorded on the job the moment the writer saves its running row (on_run_created), so a
    restart or a failure settles exactly that run and never another run of the same proposal."""
    with Session(engine, expire_on_commit=False) as session:
        job = session.get(WriteJob, job_id)
        if job is None or job.status != "running":
            return
        proposal_id, kind = job.proposal_id, job.kind
        organization_id = None
        first_attempt = not job.requeues
        LOG.info("write_job.started job=%s proposal_id=%s kind=%s", job_id, proposal_id, kind)
        try:
            proposal = session.get(Proposal, proposal_id)
            if proposal is None:
                raise ValueError("Proposal not found")
            organization_id = proposal.organization_id
            if proposal.membership_id is not None:
                from app.core import tenancy

                if kind not in ("write_proposal", "write_from_input"):
                    raise ValueError("This workflow is unavailable for private drafts")
                tenancy.scope(session, proposal.organization_id, proposal.membership_id, private_only=True)
            from app.services import runtime_resolver

            with runtime_resolver.bind_proposal(proposal_id):  # its owner's Hermes runtime (staging 04)
                run = run_write(session, proposal_id, kind, json.loads(job.payload_json or "{}"), background=True,
                                on_run_created=lambda created: _record_run(engine, job_id, created.id),
                                requeue_on_interrupt=first_attempt)
        except proposal_writer_service.TransportRequeue as exc:
            session.rollback()
            LOG.warning("write_job.transport_requeue job=%s proposal_id=%s error=%s", job_id, proposal_id,
                        redact(str(exc)))
            try:
                if _requeue(engine, job_id):
                    return
            except Exception:
                LOG.exception("write_job.requeue_failed job=%s; failing it instead", job_id)
            try:
                _finish(engine, job_id, "failed", error=describe_error(exc))
            except Exception:
                LOG.exception("write_job.finish_failed job=%s; the worker or the next start settles it", job_id)
            return
        except Exception as exc:
            session.rollback()
            error = describe_error(exc)
            LOG.warning("write_job.failed job=%s proposal_id=%s error=%s", job_id, proposal_id, error)
            try:
                _finish(engine, job_id, "failed", error=error)
            except Exception:
                LOG.exception("write_job.finish_failed job=%s; the worker or the next start settles it", job_id)
            return
        run_id, run_status = run.id, run.status
        run_error = redact(run.error_message) if run.error_message else None
    failed = run_status == "failed"
    LOG.info("write_job.%s job=%s proposal_id=%s agent_run_id=%s", "failed" if failed else "completed", job_id,
             proposal_id, run_id)
    _finish(engine, job_id, "failed" if failed else "completed", error=run_error if failed else None, run_id=run_id)
    if not failed:
        # FB-32: the new draft's preview is rendered in the background now (committed above), so it is cached before
        # the person opens it.
        from app.services import preview_cache

        preview_cache.warm(organization_id, proposal_id)


def run_write_worker(engine, stop: threading.Event, *, poll_seconds: float = 2.0) -> None:
    """Claim jobs up to the cap and run each in a daemon thread; poll every ``poll_seconds``.

    The threads are tracked by job id. A job still running after its thread has ended (the thread died before it
    could settle the job) is settled by reap_dead, so it never holds a cap slot until the next restart."""
    from app.core.config import get_settings

    from app.services import model_rotation

    from app.services import intake_hold

    threads: dict[UUID, threading.Thread] = {}
    hold = model_rotation.HoldLog(LOG, "write worker")
    gate = intake_hold.HoldLog(LOG, "write worker")
    while not stop.is_set():
        try:
            reap_dead(engine, threads)
            cap = get_settings().pipeline_concurrency
            # claim_next claims nothing while a rotation or a gateway restart is pending; checked here too so each
            # hold is logged.
            while (not stop.is_set() and not hold.update(model_rotation.rotation_pending())
                   and not gate.update(intake_hold.held_engine(engine))):
                job_id = claim_next(engine, cap)
                if job_id is None:
                    break
                thread = threading.Thread(target=_execute_logged, args=(engine, job_id), daemon=True,
                                          name=f"write-job-{job_id}")
                threads[job_id] = thread
                thread.start()
        except Exception:
            # DB outage or incomplete startup migration: queued jobs stay durable and are claimed later.
            LOG.exception("write worker iteration failed; queued writes retained")
        stop.wait(poll_seconds)


def reap_dead(engine, threads: dict[UUID, threading.Thread]) -> int:
    """Settle every job of this process whose thread has ended while the job is still running. Returns the count.

    No restart happened, so INTERRUPTED is never used here. A recorded run that already completed (only settling the
    job failed) completes the job; one that failed fails it with the run's error; a run still running, or none
    recorded, fails the job (and that run) with STOPPED."""
    dead = [job_id for job_id, thread in threads.items() if not thread.is_alive()]
    if not dead:
        return 0
    failed = 0
    with Session(engine) as session:
        now = _now()
        for job_id in dead:
            job = session.get(WriteJob, job_id)
            if job is not None and job.status == "running":
                _settle_dead(session, job, now)
                failed += 1
        session.commit()
    for job_id in dead:
        threads.pop(job_id, None)
    if failed:
        LOG.warning("write_job.reaped count=%d", failed)
    return failed


def _execute_logged(engine, job_id: UUID) -> None:
    try:
        execute(engine, job_id)
    except Exception:
        LOG.exception("write_job.crashed job=%s; the worker fails it once the thread has ended", job_id)


def _settle_by_run(session: Session, job: WriteJob, now: datetime, message: str) -> None:
    """Settle a running job by its recorded writer run: a completed run completes the job (only settling the job was
    cut) and records its generation if that was cut too (generation_usage.add_row), a failed run fails it with the run's redacted error, and a run still running, or none recorded, fails the
    job (and that run) with ``message``."""
    run = session.get(AgentRun, job.agent_run_id) if job.agent_run_id is not None else None
    if run is not None and run.status == "completed":
        job.status, job.error = "completed", None
        if job.kind in generation_usage.COUNTED_KINDS:
            # The process may have stopped between the writer's run and its row: count it now, at most once.
            generation_usage.add_row(session, run)
    elif run is not None and run.status == "failed":
        job.status, job.error = "failed", redact(run.error_message) if run.error_message else message
    else:
        if run is not None and run.status == "running":
            run.tokens_used = llm_ledger.total_tokens(agent_run_id=run.id)[0]
            run.status, run.error_message, run.completed_at = "failed", message, now
            session.add(run)
        job.status, job.error = "failed", message
    job.finished_at = now
    session.add(job)


def _settle_dead(session: Session, job: WriteJob, now: datetime) -> None:
    """The reaper's rule: no restart happened, so a cut job fails with STOPPED."""
    _settle_by_run(session, job, now, STOPPED)


def _fail_interrupted(session: Session, job: WriteJob, now: datetime) -> None:
    """Startup recovery, by the reaper's rule: a run that completed completes the job, one that failed fails it with
    its error, and a run still running (failed too) or none recorded fails the job with INTERRUPTED."""
    _settle_by_run(session, job, now, INTERRUPTED)


def recover_interrupted(engine) -> int:
    """At startup: every running job is settled by its recorded writer run (_fail_interrupted): completed when the run
    completed, failed with the run's error when it failed, else failed with INTERRUPTED (and a running run with it).
    Returns the number of jobs. A run that already settled is left as it is; queued jobs wait for the worker."""
    with Session(engine) as session:
        jobs = list(session.exec(select(WriteJob).where(WriteJob.status == "running")))
        now = _now()
        for job in jobs:
            _fail_interrupted(session, job, now)
        session.commit()
    if jobs:
        LOG.warning("write_job.recovered count=%d", len(jobs))
    return len(jobs)


def recover_at_startup(engine) -> int:
    """recover_interrupted whenever the write_job table exists, whether or not this process runs the worker."""
    from sqlalchemy import inspect

    if not inspect(engine).has_table(WriteJob.__tablename__):
        return 0
    count = recover_interrupted(engine)
    drop_reservations(engine)
    fail_orphaned_writer_runs(engine)
    return count


def fail_orphaned_writer_runs(engine) -> int:
    """Fail proposal and planning-document runs cut by a restart unless an active job owns their recovery."""
    with Session(engine) as session:
        owned = set(session.exec(select(WriteJob.agent_run_id).where(WriteJob.status.in_(ACTIVE),
                                                                     WriteJob.agent_run_id.is_not(None))).all())
        runs = [run for run in session.exec(select(AgentRun).where(
            AgentRun.agent_name.in_(("proposal_writer", "planning_documents")),
            AgentRun.status == "running",
        )) if run.id not in owned]
        now = _now()
        for run in runs:
            run.tokens_used = llm_ledger.total_tokens(agent_run_id=run.id)[0]
            run.status, run.error_message, run.completed_at = "failed", INTERRUPTED, now
            session.add(run)
        session.commit()
    if runs:
        LOG.warning("write_job.orphaned_writer_runs_failed count=%d", len(runs))
    return len(runs)


def jobs_for(session: Session, proposal_id: UUID, *, active: bool = False) -> list[WriteJob]:
    """The proposal's write jobs, newest first; with ``active`` only the queued or running one (at most one exists).
    A reservation (``reserve``) is not a job and is never among them."""
    query = select(WriteJob).where(WriteJob.proposal_id == proposal_id, WriteJob.status != RESERVED)
    if active:
        query = query.where(WriteJob.status.in_(ACTIVE))
    return list(session.exec(query.order_by(WriteJob.created_at.desc())).all())


def job_for(session: Session, proposal_id: UUID, job_id: UUID) -> WriteJob | None:
    job = session.get(WriteJob, job_id)
    return job if job is not None and job.proposal_id == proposal_id and job.status != RESERVED else None


def held(job: WriteJob) -> str | None:
    """Why a queued job is not starting: model_rotation.HELD while a rotation is pending, intake_hold.HELD while a
    gateway restart is pending (10-20), else None (read time only)."""
    from sqlalchemy.orm import object_session

    from app.services import intake_hold, model_rotation

    if job.status != "queued":
        return None
    session = object_session(job)
    return model_rotation.held() or (intake_hold.held_reason(session) if session is not None else None)
