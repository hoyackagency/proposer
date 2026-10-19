import shutil
import tempfile
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import GeneratedDocument, Proposal
from app.schemas.document import GeneratedDocumentRead
from app.services.document_service import generate_docx, generate_markdown, generate_pdf, render_preview_html

from app.services.adversarial.service import delivery_guard
from app.services.export_check.model import ExportBlocked


def review_settled(session, proposal_id):
    """409 only while the latest draft's one-time adversarial review is in progress."""
    try:
        delivery_guard(session, proposal_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


router = APIRouter(prefix="/proposals/{proposal_id}/documents", tags=["documents"])


GENERATORS = {"markdown": generate_markdown, "docx": generate_docx, "pdf": generate_pdf}


def _export(proposal_id: UUID, session, kind: str, force: bool):
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        review_settled(session, proposal_id)
        return GENERATORS[kind](session, proposal_id, force=force)
    except ExportBlocked as blocked:
        return JSONResponse(status_code=422, content={"detail": "export blocked", "check_report": blocked.report.model_dump(mode="json")})
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/docx", response_model=GeneratedDocumentRead)
def create_docx(proposal_id: UUID, session: SessionDep, force: bool = False):
    return _export(proposal_id, session, "docx", force)


@router.post("/markdown", response_model=GeneratedDocumentRead)
def create_markdown(proposal_id: UUID, session: SessionDep, force: bool = False):
    return _export(proposal_id, session, "markdown", force)


@router.post("/pdf", response_model=GeneratedDocumentRead)
def create_pdf(proposal_id: UUID, session: SessionDep, force: bool = False):
    return _export(proposal_id, session, "pdf", force)


@router.post("/check")
def check_document(proposal_id: UUID, session: SessionDep, format: Literal["markdown", "docx", "pdf"]) -> dict:
    """Dry run: render into a temporary directory, return the check report, persist nothing."""
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    directory = Path(tempfile.mkdtemp(prefix="export-check-"))
    try:
        record = GENERATORS[format](session, proposal_id, output_dir=directory, persist=False)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    return record.check_report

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
    if document.format == "pdf":
        return FileResponse(
            document.storage_key,
            filename=document.filename,
            media_type="application/pdf",
            content_disposition_type="inline",
        )
    return FileResponse(document.storage_key, filename=document.filename)
