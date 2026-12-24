import logging
import traceback
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlmodel import select

from app.api.deps import SessionDep
from app.core import auth
from app.models import AgentRun, Proposal, QARecord, WriteJob
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.schemas.agent import AgentRunRead, WriteJobRead
from app.schemas.gov import GovDraftUpdate
from app.schemas.proposal_writer import (PLANNING_ENGAGEMENT_KINDS, ProposalDraftUpdate, ProposalSectionRegenerateRequest,
                                        ProposalWriterInputRequest, ProposalWriterRequest)
from app.schemas.usage import GenerationLimitResponse
from app.services.agent_service import run_cross_examination, run_pain_chain
from app.services.exhibits import ExhibitValidationError
from app.services.hermes_client import redact
from app.services import generation_usage, offers, preview_cache, write_jobs
from app.services.commercial import BillingRateMissing
from app.services.gov_writer_service import BidNeedsPrice
from app.services.variants.registry import RetiredVariantError
from app.services.engine_pricing import ConflictError, refuse_ignored_rate
from app.services.proposal_writer_service import (
    WriterOutputError,
    regenerate_proposal_section,
    run_proposal_writer,
    update_latest_proposal_draft,
)
from app.services.proposal_service import _cross_to_dict, _pain_to_dict

router = APIRouter(prefix="/proposals/{proposal_id}/agents", tags=["agents"])
LOGGER = logging.getLogger("app.agents")


@router.post("/cross-examine")
def cross_examine(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return _cross_to_dict(run_cross_examination(session, proposal_id))


@router.post("/pain-chain")
def pain_chain(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return _pain_to_dict(run_pain_chain(session, proposal_id))


@router.post("/research")
def research(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {"status": "deferred", "message": "Deep research is planned for Phase 4."}


@router.post("/scope")
def scope(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {"status": "deferred", "message": "Scope writer agent is planned after the core proposal draft path."}


@router.post("/pricing")
def pricing(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {"status": "deferred", "message": "Use the pricing endpoints for deterministic MVP calculators."}


# What a write may be asked to charge. Without these a write is text, which stays open to keys.
PRICE_FIELDS = ("pricing_method", "billing_rate_override", "payment_terms", "target_budget", "target_monthly_budget",
                "planning_tier", "planning_billing", "engagement_term")


def _require_person_for_price(proposal: Proposal, payload: ProposalWriterRequest | None, principal) -> None:
    if payload is not None and any(getattr(payload, name) is not None for name in PRICE_FIELDS):
        offers.require_person(proposal, principal)


def _queue_write(session: SessionDep, proposal_id: UUID, kind: str, payload) -> JSONResponse:
    """?background=true: queue the write and answer 202 with the job; poll GET write-jobs/{id}."""
    if kind == "write_from_input" and payload.definition_snapshot_id is not None:
        snapshot = session.get(ProposalDefinitionSnapshot, payload.definition_snapshot_id)
        if snapshot is None or snapshot.proposal_id != proposal_id:
            raise HTTPException(status_code=404, detail=write_jobs.SNAPSHOT_NOT_FOUND)
    try:
        job = write_jobs.enqueue(session, proposal_id, kind, write_jobs.payload_for(payload))
    except write_jobs.WriteBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except generation_usage.GenerationLimitReached as exc:
        session.rollback()
        raise HTTPException(status_code=402, detail=exc.detail()) from exc
    return JSONResponse(status_code=202, content=_job_read(job).model_dump(mode="json"))


def _job_read(job: WriteJob) -> WriteJobRead:
    """The job as the API answers it, with held computed at read time."""
    return WriteJobRead.model_validate(job).model_copy(update={"held": write_jobs.held(job)})


def _refuse_sync_write(session: SessionDep, proposal_id: UUID, kind: str) -> UUID | None:
    """409 while a background write for the proposal is queued or running: one writer at a time per proposal. Then
    the plan's limits and its one running generation per workspace (``_refuse_over_limit``: 402, or 409
    ``generation_in_progress``); returns the write's reservation."""
    try:
        write_jobs.refuse_sync_write(session, proposal_id)
    except write_jobs.WriteBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _refuse_over_limit(session, proposal_id, kind)


def _refuse_over_limit(session: SessionDep, proposal_id: UUID, kind: str) -> UUID | None:
    """402 when the generation would go past a limit of the proposal's organization's plan: a new proposal past the
    month's proposals, a revision past the proposal's revisions (generation_usage.check). The proposal is looked up in
    the caller's scope first (404): the check reads past tenancy, and its 402 names the plan and the usage.

    When the plan limits it, the generation's place is reserved under the check's lock (write_jobs.reserve), so it is
    counted while it runs. Returns the reservation, None when nothing limits it; the caller releases it in a
    ``finally`` (write_jobs.release) unless generation_usage.record has."""
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        # A synchronous full write is also refused while the workspace's plan has it at its concurrency limit (one
        # generation at a time); a section regeneration is not a full generation and is never refused for that.
        limited = generation_usage.check(session, proposal_id, kind,
                                         refuse_busy=kind != generation_usage.SECTION_KIND)
    except generation_usage.GenerationLimitReached as exc:
        session.rollback()
        raise HTTPException(status_code=402, detail=exc.detail()) from exc
    except generation_usage.GenerationInProgress as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    if not limited:
        session.rollback()  # the check's read ends here; the generation starts its own transaction
        return None
    return write_jobs.reserve(session, proposal_id, kind)  # its commit ends the check's lock


def _refuse_planning_for_client(proposal: Proposal, payload: ProposalWriterRequest | None) -> None:
    """A planning engagement is priced by the planning calculator (Hoyack's calibrated hours), which only the internal
    organization may use (auth.PLANNING_CALCULATOR_ROUTES): 403 for a client or partner organization's proposal."""
    if payload is not None and payload.engagement_kind in PLANNING_ENGAGEMENT_KINDS and not auth.is_internal(proposal.organization_id):
        raise HTTPException(status_code=403, detail=auth.PLANNING_CALCULATOR_REFUSAL)


def _refuse_ignored_rate(session: SessionDep, proposal: Proposal, payload: ProposalWriterRequest | None) -> None:
    """409 when the rate sent with a write would change nothing, because the proposal's offer sets the price."""
    try:
        refuse_ignored_rate(session, proposal, payload.billing_rate_override if payload is not None else None)
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


_LIMIT_REACHED = {402: {"model": GenerationLimitResponse,
                         "description": "The generation would go past a limit of the organization's plan."}}


@router.post("/write-proposal", response_model=AgentRunRead, responses={202: {"model": WriteJobRead}, **_LIMIT_REACHED})
def write_proposal(
    proposal_id: UUID,
    session: SessionDep,
    payload: ProposalWriterRequest | None = None,
    background: bool = False,
    principal=auth.Caller,
) -> AgentRun:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    _require_person_for_price(proposal, payload, principal)
    _refuse_planning_for_client(proposal, payload)
    _refuse_ignored_rate(session, proposal, payload)
    if background:
        return _queue_write(session, proposal_id, "write_proposal", payload)
    reservation = _refuse_sync_write(session, proposal_id, "write_proposal")
    try:
        return write_jobs.run_write(session, proposal_id, "write_proposal", payload, writer=run_proposal_writer,
                                    reservation=reservation)
    except ValidationError as exc:
        # A pydantic ValidationError is a ValueError; it means the model's output did not fit the draft schema.
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: the model output did not match the draft schema: {redact(str(exc))}") from exc
    except WriterOutputError as exc:
        # Also a ValueError: the model answered without JSON.
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc
    except (BillingRateMissing, BidNeedsPrice, RetiredVariantError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc
    finally:
        write_jobs.release(session.get_bind(), reservation)


@router.post("/write-from-input", response_model=AgentRunRead,
             responses={202: {"model": WriteJobRead}, **_LIMIT_REACHED})
def write_proposal_from_input(
    proposal_id: UUID,
    session: SessionDep,
    payload: ProposalWriterInputRequest,
    background: bool = False,
    principal=auth.Caller,
) -> AgentRun:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    _require_person_for_price(proposal, payload, principal)
    _refuse_planning_for_client(proposal, payload)
    _refuse_ignored_rate(session, proposal, payload)
    LOGGER.info(
        "write_from_input.received proposal_id=%s input_chars=%s definition_snapshot_id=%s constraint_chars=%s profile=%s pricing_method=%s research_mode=%s force_llm=%s engagement_kind=%s background=%s",
        proposal_id,
        len(payload.input_text or ""),
        payload.definition_snapshot_id,
        len(payload.adversarial_constraints or ""),
        payload.hermes_profile,
        payload.pricing_method,
        payload.research_mode,
        payload.force_llm,
        payload.engagement_kind,
        background,
    )
    if background:
        return _queue_write(session, proposal_id, "write_from_input", payload)
    # Before the notes are saved: a refused write changes nothing.
    reservation = _refuse_sync_write(session, proposal_id, "write_from_input")
    try:
        return _write_from_input_now(session, proposal_id, payload, reservation)
    finally:
        write_jobs.release(session.get_bind(), reservation)


def _write_from_input_now(session: SessionDep, proposal_id: UUID, payload: ProposalWriterInputRequest,
                          reservation: UUID | None) -> AgentRun:
    # The job runs these same two steps (write_jobs.run_write); the notes are saved before the writer's error mapping.
    try:
        prepared = write_jobs.prepare(session, proposal_id, "write_from_input", payload)
    except write_jobs.SnapshotNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        run = write_jobs.call_writer(session, proposal_id, prepared, writer=run_proposal_writer,
                                     reservation=reservation)
        LOGGER.info("write_from_input.completed proposal_id=%s agent_run_id=%s status=%s", proposal_id, run.id, run.status)
        return run
    except ValidationError as exc:
        LOGGER.warning("write_from_input.schema_mismatch proposal_id=%s error=%s", proposal_id, redact(str(exc)))
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: the model output did not match the draft schema: {redact(str(exc))}") from exc
    except WriterOutputError as exc:
        LOGGER.warning("write_from_input.writer_output_error proposal_id=%s error=%s", proposal_id, redact(str(exc)))
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc
    except (BillingRateMissing, BidNeedsPrice, RetiredVariantError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        LOGGER.warning("write_from_input.value_error proposal_id=%s error=%s", proposal_id, redact(str(exc)))
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        LOGGER.error("write_from_input.failed proposal_id=%s\n%s", proposal_id, redact(traceback.format_exc()))
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc


@router.get("/write-jobs", response_model=list[WriteJobRead])
def list_write_jobs(proposal_id: UUID, session: SessionDep, active: bool = False) -> list[WriteJobRead]:
    """The proposal's write jobs, newest first. ?active=true answers only the queued or running one, so a caller that
    lost a job id after the 202 (or met a 409) can find the job again."""
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return [_job_read(job) for job in write_jobs.jobs_for(session, proposal_id, active=active)]


@router.get("/write-jobs/{job_id}", response_model=WriteJobRead)
def get_write_job(proposal_id: UUID, job_id: UUID, session: SessionDep) -> WriteJobRead:
    job = write_jobs.job_for(session, proposal_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Write job not found")
    return _job_read(job)


@router.get("/runs", response_model=list[AgentRunRead])
def list_agent_runs(proposal_id: UUID, session: SessionDep) -> list[AgentRun]:
    return list(session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal_id)).all())


@router.get("/runs/latest/proposal-writer", response_model=AgentRunRead)
def latest_proposal_writer_run(proposal_id: UUID, session: SessionDep, allow_empty: bool = False) -> AgentRun | Response:
    run = session.exec(
        select(AgentRun)
        .where(AgentRun.proposal_id == proposal_id, AgentRun.agent_name == "proposal_writer")
        .order_by(AgentRun.created_at.desc())
    ).first()
    if run is None:
        if allow_empty and session.get(Proposal, proposal_id) is not None:
            return Response(status_code=204)
        raise HTTPException(status_code=404, detail="Proposal writer run not found")
    return run


@router.patch("/draft", response_model=AgentRunRead)
def update_proposal_draft(proposal_id: UUID, session: SessionDep, payload: GovDraftUpdate | ProposalDraftUpdate,
                          principal=auth.Caller) -> AgentRun:
    if getattr(payload, "pricing", None) is not None:
        offers.require_person(session.get(Proposal, proposal_id), principal)
    try:
        run = update_latest_proposal_draft(session, proposal_id, payload)  # it commits
    except ExhibitValidationError as exc:
        raise HTTPException(status_code=422, detail={"message": "Invalid exhibits", "problems": exc.problems}) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BillingRateMissing as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    proposal = session.get(Proposal, proposal_id)
    if proposal is not None:  # FB-32: the edited draft's preview is rendered in the background
        preview_cache.warm(proposal.organization_id, proposal_id)
    return run


@router.post("/draft/regenerate-section", response_model=AgentRunRead, responses=_LIMIT_REACHED)
def regenerate_draft_section(
    proposal_id: UUID,
    session: SessionDep,
    payload: ProposalSectionRegenerateRequest,
    principal=auth.Caller,
) -> AgentRun:
    if payload.section_key == "pricing":
        offers.require_person(session.get(Proposal, proposal_id), principal)
    # Refused (402) before it runs when the plan has no room: a revision past the proposal's revisions, or, for a
    # proposal with no ledger row yet (imported, or written before the ledger), a new proposal past the month's. Its
    # place is held while it runs. Planning documents never reach here (no proposal_writer run).
    reservation = _refuse_over_limit(session, proposal_id, generation_usage.SECTION_KIND)
    try:
        run = regenerate_proposal_section(session, proposal_id, payload)
        # Never counted toward proposal_generations_per_month. A failed run leaves nothing.
        generation_usage.record(session.get_bind(), run, generation_usage.KIND_SECTION, reservation=reservation)
        return run
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WriterOutputError as exc:
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc
    except (BillingRateMissing, BidNeedsPrice, RetiredVariantError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Section regeneration failed: {redact(str(exc))}") from exc
    finally:
        write_jobs.release(session.get_bind(), reservation)


@router.get("/runs/{agent_run_id}", response_model=AgentRunRead)
def get_agent_run(proposal_id: UUID, agent_run_id: UUID, session: SessionDep) -> AgentRun:
    run = session.get(AgentRun, agent_run_id)
    if run is None or run.proposal_id != proposal_id:
        raise HTTPException(status_code=404, detail="Agent run not found")
    return run


_upsert_input_record = write_jobs.upsert_input_record  # moved to the shared body; the name stays for callers
