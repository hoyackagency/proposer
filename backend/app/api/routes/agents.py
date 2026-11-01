import logging
import traceback
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import ValidationError
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import AgentRun, Proposal, QARecord
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.schemas.agent import AgentRunRead
from app.schemas.gov import GovDraftUpdate
from app.schemas.proposal_writer import ProposalDraftUpdate, ProposalSectionRegenerateRequest, ProposalWriterInputRequest, ProposalWriterRequest
from app.services.agent_service import run_cross_examination, run_pain_chain
from app.services.exhibits import ExhibitValidationError
from app.services.hermes_client import redact
from app.services.proposal_definition import DefinitionInput
from app.services.import_service import strip_nul_bytes
from app.services.engine_pricing import ConflictError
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


@router.post("/write-proposal", response_model=AgentRunRead)
def write_proposal(
    proposal_id: UUID,
    session: SessionDep,
    payload: ProposalWriterRequest | None = None,
) -> AgentRun:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        return run_proposal_writer(session, proposal_id, payload)
    except ValidationError as exc:
        # A pydantic ValidationError is a ValueError; it means the model's output did not fit the draft schema.
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: the model output did not match the draft schema: {redact(str(exc))}") from exc
    except WriterOutputError as exc:
        # Also a ValueError: the model answered without JSON.
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc


@router.post("/write-from-input", response_model=AgentRunRead)
def write_proposal_from_input(
    proposal_id: UUID,
    session: SessionDep,
    payload: ProposalWriterInputRequest,
) -> AgentRun:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    LOGGER.info(
        "write_from_input.received proposal_id=%s input_chars=%s definition_snapshot_id=%s constraint_chars=%s profile=%s pricing_method=%s research_mode=%s force_llm=%s engagement_kind=%s",
        proposal_id,
        len(payload.input_text or ""),
        payload.definition_snapshot_id,
        len(payload.adversarial_constraints or ""),
        payload.hermes_profile,
        payload.pricing_method,
        payload.research_mode,
        payload.force_llm,
        payload.engagement_kind,
    )
    definition = None
    if payload.definition_snapshot_id is not None:
        # Source-backed Generate (guide §7): the writer reads the immutable snapshot; meeting_notes is not written.
        snapshot = session.get(ProposalDefinitionSnapshot, payload.definition_snapshot_id)
        if snapshot is None or snapshot.proposal_id != proposal_id:
            raise HTTPException(status_code=404, detail="Definition snapshot not found")
        definition = DefinitionInput(snapshot.id, snapshot.text)
    else:
        _upsert_input_record(session, proposal_id, payload.input_text)
        LOGGER.info("write_from_input.input_saved proposal_id=%s", proposal_id)
    from app.services.proposal_writer_service import RC3_REQUEST_FIELDS

    writer_payload = ProposalWriterRequest(
        **payload.model_dump(include=set(RC3_REQUEST_FIELDS)),
        target_budget=payload.target_budget,
        adversarial_constraints=payload.adversarial_constraints,
        allow_research_plan=payload.allow_research_plan,
        include_exhibits=payload.include_exhibits,
        force_llm=payload.force_llm,
        hermes_profile=payload.hermes_profile,
        research_mode=payload.research_mode,
        pricing_method=payload.pricing_method,
        billing_rate_override=payload.billing_rate_override,
        engagement_kind=payload.engagement_kind,
        planning_tier=payload.planning_tier,
        planning_scope_override=payload.planning_scope_override,
    )
    try:
        # The legacy call is unchanged; only a source-backed Generate passes the snapshot.
        run = run_proposal_writer(session, proposal_id, writer_payload, **({"definition": definition} if definition else {}))
        LOGGER.info("write_from_input.completed proposal_id=%s agent_run_id=%s status=%s", proposal_id, run.id, run.status)
        return run
    except ValidationError as exc:
        LOGGER.warning("write_from_input.schema_mismatch proposal_id=%s error=%s", proposal_id, redact(str(exc)))
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: the model output did not match the draft schema: {redact(str(exc))}") from exc
    except WriterOutputError as exc:
        LOGGER.warning("write_from_input.writer_output_error proposal_id=%s error=%s", proposal_id, redact(str(exc)))
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc
    except ValueError as exc:
        LOGGER.warning("write_from_input.value_error proposal_id=%s error=%s", proposal_id, redact(str(exc)))
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        LOGGER.error("write_from_input.failed proposal_id=%s\n%s", proposal_id, redact(traceback.format_exc()))
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc


@router.get("/runs", response_model=list[AgentRunRead])
def list_agent_runs(proposal_id: UUID, session: SessionDep) -> list[AgentRun]:
    return list(session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal_id)).all())


@router.get("/runs/latest/proposal-writer", response_model=AgentRunRead)
def latest_proposal_writer_run(proposal_id: UUID, session: SessionDep) -> AgentRun:
    run = session.exec(
        select(AgentRun)
        .where(AgentRun.proposal_id == proposal_id, AgentRun.agent_name == "proposal_writer")
        .order_by(AgentRun.created_at.desc())
    ).first()
    if run is None:
        raise HTTPException(status_code=404, detail="Proposal writer run not found")
    return run


@router.patch("/draft", response_model=AgentRunRead)
def update_proposal_draft(proposal_id: UUID, session: SessionDep, payload: GovDraftUpdate | ProposalDraftUpdate) -> AgentRun:
    try:
        return update_latest_proposal_draft(session, proposal_id, payload)
    except ExhibitValidationError as exc:
        raise HTTPException(status_code=422, detail={"message": "Invalid exhibits", "problems": exc.problems}) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/draft/regenerate-section", response_model=AgentRunRead)
def regenerate_draft_section(
    proposal_id: UUID,
    session: SessionDep,
    payload: ProposalSectionRegenerateRequest,
) -> AgentRun:
    try:
        return regenerate_proposal_section(session, proposal_id, payload)
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WriterOutputError as exc:
        raise HTTPException(status_code=502, detail=f"Proposal writer failed: {redact(str(exc))}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Section regeneration failed: {redact(str(exc))}") from exc


@router.get("/runs/{agent_run_id}", response_model=AgentRunRead)
def get_agent_run(proposal_id: UUID, agent_run_id: UUID, session: SessionDep) -> AgentRun:
    run = session.get(AgentRun, agent_run_id)
    if run is None or run.proposal_id != proposal_id:
        raise HTTPException(status_code=404, detail="Agent run not found")
    return run


def _upsert_input_record(session: SessionDep, proposal_id: UUID, input_text: str) -> QARecord:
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
