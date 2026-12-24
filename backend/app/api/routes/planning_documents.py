from collections.abc import Callable
from typing import TypeVar
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from sqlmodel import Session

from app.api.channel import ChannelDep
from app.api.deps import SessionDep
from app.core.auth import Caller
from app.models import AgentRun, PlanningDocument, Proposal, WriteJob
from app.schemas.agent import AgentRunRead, WriteJobRead
from app.schemas.planning_document import (
    PlanningCatalogItem,
    PlanningCatalogRead,
    PlanningDocumentEdit,
    PlanningDocumentRead,
    PlanningDocumentReview,
    PlanningDocumentSelection,
    PlanningDocumentVersionRead,
    PlanningGenerateRequest,
    PlanningSettingsRead,
    PlanningSettingsUpdate,
)
from app.services import offers, write_jobs
from app.services.planning_documents import service, templates
from app.services.planning_documents.catalog import DOCUMENT_CATALOG, planning_settings
from app.services.planning_documents.generate import generate_documents
from app.services.planning_documents.service import UNSET

router = APIRouter(prefix="/proposals/{proposal_id}/planning-documents", tags=["planning-documents"])
T = TypeVar("T")


def _call(session: Session, fn: Callable[..., T], *args, **kwargs) -> T:
    try:
        return fn(session, *args, **kwargs)
    except LookupError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except PermissionError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _read(session: Session, document: PlanningDocument) -> PlanningDocumentRead:
    current = next((row for row in document.versions if row.version == document.current_version), None)
    source = service._source_for_version(session, current) if current is not None else None
    versions = sorted(document.versions, key=lambda row: row.version, reverse=True)
    return PlanningDocumentRead(
        id=document.id,
        proposal_id=document.proposal_id,
        kind=document.kind,
        title=document.title,
        selected=document.selected,
        current_version=document.current_version,
        created_at=document.created_at,
        updated_at=document.updated_at,
        formats=list(DOCUMENT_CATALOG[document.kind]["formats"]),
        content=current.content if current is not None else None,
        source_id=source.id if source is not None else None,
        versions=[PlanningDocumentVersionRead(
            id=row.id,
            version=row.version,
            status=row.status,
            content_sha256=row.content_sha256,
            definition_snapshot_id=row.definition_snapshot_id,
            agent_run_id=row.agent_run_id,
            channel=row.channel,
            created_at=row.created_at,
            reviewed_at=row.reviewed_at,
        ) for row in versions],
    )


@router.get("/catalog", response_model=PlanningCatalogRead)
def catalog(proposal_id: UUID, session: SessionDep) -> PlanningCatalogRead:
    proposal = _call(session, service._proposal, proposal_id)
    names = templates.document_names(session, proposal)  # the proposal's template names its documents (FB-16)
    return PlanningCatalogRead(
        settings=PlanningSettingsRead(**planning_settings(proposal)),
        items=[PlanningCatalogItem(
            kind=kind,
            title=names[kind].title if kind in names else entry["title"],
            order=entry["order"],
            formats=list(entry["formats"]),
            dependencies=list(entry["dependencies"]),
            description=entry["description"],
            retired=entry["retired"],
        ) for kind, entry in sorted(DOCUMENT_CATALOG.items(), key=lambda item: item[1]["order"])],
    )


@router.get("", response_model=list[PlanningDocumentRead])
def list_documents(proposal_id: UUID, session: SessionDep) -> list[PlanningDocumentRead]:
    rows = _call(session, service.list_documents, proposal_id)
    return [_read(session, row) for row in rows]


@router.put("/settings", response_model=PlanningSettingsRead)
def update_settings(
    proposal_id: UUID,
    payload: PlanningSettingsUpdate,
    session: SessionDep,
    principal=Caller,
) -> PlanningSettingsRead:
    fields = payload.model_fields_set
    if payload.apply_profile or fields & {"methodology", "max_block_hours"}:
        offers.require_person(session.get(Proposal, proposal_id), principal)
    for name in ("profile", "kinds", "methodology"):
        if name in fields and getattr(payload, name) is None:
            raise HTTPException(status_code=422, detail=f"{name} cannot be null")
    proposal = _call(
        session,
        service.update_settings,
        proposal_id,
        profile=payload.profile,
        kinds=payload.kinds,
        methodology=payload.methodology,
        max_block_hours=payload.max_block_hours if "max_block_hours" in fields else UNSET,
        apply_profile=payload.apply_profile,
    )
    return PlanningSettingsRead(**planning_settings(proposal))


def _job_read(job: WriteJob) -> WriteJobRead:
    return WriteJobRead.model_validate(job).model_copy(update={"held": write_jobs.held(job)})


@router.post("/generate", response_model=AgentRunRead, responses={202: {"model": WriteJobRead}})
def generate(
    proposal_id: UUID,
    payload: PlanningGenerateRequest,
    session: SessionDep,
    background: bool = True,
) -> AgentRun:
    _call(session, service._proposal, proposal_id)
    try:
        write_jobs.snapshot_definition(session, proposal_id, payload.definition_snapshot_id)
        if background:
            job = write_jobs.enqueue(
                session, proposal_id, "planning_documents", write_jobs.payload_for(payload)
            )
            return JSONResponse(status_code=202, content=_job_read(job).model_dump(mode="json"))
        write_jobs.refuse_sync_write(session, proposal_id)
        return write_jobs.run_write(
            session, proposal_id, "planning_documents", payload, writer=generate_documents
        )
    except write_jobs.SnapshotNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except write_jobs.WriteBusy as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.post("/{document_id}/versions/{version_id}/engine-run", status_code=201)
def create_jira_engine_run(
    proposal_id: UUID,
    document_id: UUID,
    version_id: UUID,
    session: SessionDep,
    channel: ChannelDep,
) -> dict:
    from app.api.routes.engine_runs import _full

    run = _call(session, service.create_run_from_jira, proposal_id, document_id, version_id, created_by=channel)
    return _full(run)


@router.get("/{document_id}", response_model=PlanningDocumentRead)
def get_document(proposal_id: UUID, document_id: UUID, session: SessionDep) -> PlanningDocumentRead:
    return _read(session, _call(session, service.get_document, proposal_id, document_id))


@router.put("/{document_id}", response_model=PlanningDocumentRead)
def edit_document(
    proposal_id: UUID,
    document_id: UUID,
    payload: PlanningDocumentEdit,
    session: SessionDep,
) -> PlanningDocumentRead:
    _call(
        session,
        service.edit_document,
        proposal_id,
        document_id,
        payload.content,
        channel=payload.channel,
        expected_version=payload.expected_version,
    )
    return _read(session, _call(session, service.get_document, proposal_id, document_id))


@router.post("/{document_id}/review", response_model=PlanningDocumentRead)
def review_document(
    proposal_id: UUID,
    document_id: UUID,
    session: SessionDep,
    payload: PlanningDocumentReview | None = None,
) -> PlanningDocumentRead:
    channel = payload.channel if payload is not None else "owner"
    _call(session, service.review_document, proposal_id, document_id, channel=channel)
    return _read(session, _call(session, service.get_document, proposal_id, document_id))


@router.post("/{document_id}/selection", response_model=PlanningDocumentRead)
def set_selection(
    proposal_id: UUID,
    document_id: UUID,
    payload: PlanningDocumentSelection,
    session: SessionDep,
) -> PlanningDocumentRead:
    row = _call(session, service.set_selection, proposal_id, document_id, payload.selected)
    return _read(session, row)


@router.get("/{document_id}/download")
def download_document(
    proposal_id: UUID,
    document_id: UUID,
    session: SessionDep,
    export_format: str = Query(alias="format"),
) -> Response:
    result = _call(session, service.download, proposal_id, document_id, export_format)
    return Response(
        content=result.content,
        media_type=result.media_type,
        headers={"Content-Disposition": f'attachment; filename="{result.filename}"'},
    )
