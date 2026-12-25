"""Proposal sources and the deterministic definition preview/snapshots. No route here calls a model or starts Conch."""

from collections.abc import Callable
from typing import TypeVar
from uuid import UUID

from fastapi import APIRouter, File, HTTPException, Response, UploadFile

from app.api.deps import SessionDep
from app.core.config import get_settings
from app.schemas.proposal_source import (
    DefinitionRead,
    EarlierInputResult,
    NoteCreate,
    ProposalSourceRead,
    RecordingImport,
    SnapshotCreate,
    SnapshotRead,
    SourceUpdate,
)
from app.services import conch_client, proposal_definition, proposal_sources

router = APIRouter(prefix="/proposals/{proposal_id}", tags=["proposal-sources"])

MAX_DOCUMENT_BYTES = 25 * 1024 * 1024
T = TypeVar("T")


def _call(session: SessionDep, fn: Callable[..., T], *args, **kwargs) -> T:
    """Map service exceptions to HTTP statuses; the session is rolled back on any refusal."""
    try:
        return fn(session, *args, **kwargs)
    except LookupError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except (PermissionError, proposal_definition.StaleDefinition, proposal_sources.BindingConflict) as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except proposal_sources.RecordingImportFailed as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/sources", response_model=list[ProposalSourceRead])
def list_sources(proposal_id: UUID, session: SessionDep) -> list[ProposalSourceRead]:
    rows = _call(session, proposal_sources.list_sources, proposal_id)
    return [ProposalSourceRead.from_row(row) for row in rows]


@router.post("/sources/documents", response_model=ProposalSourceRead, status_code=201)
def add_document(proposal_id: UUID, session: SessionDep, file: UploadFile = File(...)) -> ProposalSourceRead:
    data = file.file.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise HTTPException(status_code=413, detail="The document is larger than 25 MB")
    row = _call(session, proposal_sources.add_document, proposal_id, file.filename or "document", data)
    return ProposalSourceRead.from_row(row)


@router.post("/sources/notes", response_model=ProposalSourceRead, status_code=201)
def add_note(proposal_id: UUID, payload: NoteCreate, session: SessionDep) -> ProposalSourceRead:
    row = _call(session, proposal_sources.add_note, proposal_id, payload.title, payload.text, payload.supersedes_id,
                selected=payload.selected)
    return ProposalSourceRead.from_row(row)


@router.post("/sources/earlier-input", response_model=EarlierInputResult, status_code=201,
             responses={200: {"model": EarlierInputResult, "description": "Nothing left to move"}})
def adopt_earlier_input(proposal_id: UUID, session: SessionDep, response: Response) -> EarlierInputResult:
    """Move earlier free-text input (meeting notes not yet moved, plus proposal notes) into one unselected note for the
    person to review. 201 when moved; 200 with adopted false when there is nothing to move (a repeat call)."""
    row, adopted = _call(session, proposal_sources.adopt_earlier_input, proposal_id)
    if not adopted:
        response.status_code = 200
    return EarlierInputResult(adopted=adopted, source=ProposalSourceRead.from_row(row) if row is not None else None)


@router.post("/sources/recordings",response_model=ProposalSourceRead, status_code=201)
def import_recording(proposal_id: UUID, payload: RecordingImport, session: SessionDep) -> ProposalSourceRead:
    if not get_settings().conch_enabled:
        raise HTTPException(status_code=503, detail="Meeting recordings are not switched on yet.")
    row = _call(session, proposal_sources.import_existing_recording, conch_client.get_conch_client(), proposal_id,
                payload.job_id)
    return ProposalSourceRead.from_row(row)


@router.patch("/sources/{source_id}", response_model=ProposalSourceRead)
def update_source(proposal_id: UUID, source_id: UUID, payload: SourceUpdate, session: SessionDep) -> ProposalSourceRead:
    row = _call(session, proposal_sources.update_source, proposal_id, source_id, selected=payload.selected,
                position=payload.position, reviewed=payload.reviewed, archived=payload.archived)
    return ProposalSourceRead.from_row(row)


@router.get("/definition", response_model=DefinitionRead)
def get_definition(proposal_id: UUID, session: SessionDep) -> DefinitionRead:
    definition = _call(session, proposal_definition.compose_definition, proposal_id)
    return DefinitionRead(text=definition.text, manifest=definition.manifest,
                          definition_hash=definition.definition_hash, chars=len(definition.text))


@router.post("/definition/snapshots", response_model=SnapshotRead, status_code=201)
def create_snapshot(proposal_id: UUID, payload: SnapshotCreate, session: SessionDep) -> SnapshotRead:
    snapshot = _call(session, proposal_definition.create_snapshot, proposal_id, payload.expected_hash)
    return SnapshotRead(id=snapshot.id, definition_hash=snapshot.definition_hash, chars=len(snapshot.text))
