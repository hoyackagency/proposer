from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import GeneratedDocument, Proposal
from app.schemas.document import GeneratedDocumentRead
from app.services.document_service import generate_docx, generate_markdown, generate_pdf, render_preview_html

from app.services.adversarial.service import delivery_guard, bind_export, guard_download


def approved(session, proposal_id):
    try:
        return delivery_guard(session, proposal_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


router = APIRouter(prefix="/proposals/{proposal_id}/documents", tags=["documents"])


@router.post("/docx", response_model=GeneratedDocumentRead)
def create_docx(proposal_id: UUID, session: SessionDep) -> GeneratedDocument:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        panel = approved(session, proposal_id)
        document = generate_docx(session, proposal_id)
        # Recheck after rendering so a concurrent edit cannot attach stale approval.
        approved(session, proposal_id)
        bind_export(session, document, panel)
        return document
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/markdown", response_model=GeneratedDocumentRead)
def create_markdown(proposal_id: UUID, session: SessionDep) -> GeneratedDocument:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        panel = approved(session, proposal_id)
        document = generate_markdown(session, proposal_id)
        # Recheck after rendering so a concurrent edit cannot attach stale approval.
        approved(session, proposal_id)
        bind_export(session, document, panel)
        return document
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/pdf", response_model=GeneratedDocumentRead)
def create_pdf(proposal_id: UUID, session: SessionDep) -> GeneratedDocument:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        panel = approved(session, proposal_id)
        document = generate_pdf(session, proposal_id)
        # Recheck after rendering so a concurrent edit cannot attach stale approval.
        approved(session, proposal_id)
        bind_export(session, document, panel)
        return document
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/preview", response_class=HTMLResponse)
def preview_document(proposal_id: UUID, session: SessionDep) -> HTMLResponse:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        return HTMLResponse(render_preview_html(session, proposal_id))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("", response_model=list[GeneratedDocumentRead])
def list_documents(proposal_id: UUID, session: SessionDep) -> list[GeneratedDocument]:
    return list(session.exec(select(GeneratedDocument).where(GeneratedDocument.proposal_id == proposal_id)).all())


@router.get("/{document_id}")
def download_document(proposal_id: UUID, document_id: UUID, session: SessionDep) -> FileResponse:
    document = session.get(GeneratedDocument, document_id)
    if document is None or document.proposal_id != proposal_id:
        raise HTTPException(status_code=404, detail="Document not found")
    try:
        guard_download(session, proposal_id, document_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if document.format == "pdf":
        return FileResponse(
            document.storage_key,
            filename=document.filename,
            media_type="application/pdf",
            content_disposition_type="inline",
        )
    return FileResponse(document.storage_key, filename=document.filename)
