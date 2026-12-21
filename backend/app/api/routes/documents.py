import logging
import shutil
import tempfile
import time
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import GeneratedDocument, Proposal
from app.schemas.document import GeneratedDocumentRead
from app.services import file_store
from app.services.document_service import DraftUnavailable, generate_docx, generate_markdown, generate_pdf, render_preview_html

from app.services import document_storage
from app.services.adversarial.service import delivery_guard
from app.services.export_check import gate
from app.services.visuals.automatic import export_hold
from app.services.export_check.model import ExportBlocked

LOGGER = logging.getLogger(__name__)


def review_settled(session, proposal_id):
    """409 only while the latest draft's one-time adversarial review is in progress."""
    try:
        delivery_guard(session, proposal_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


router = APIRouter(prefix="/proposals/{proposal_id}/documents", tags=["documents"])


GENERATORS = {"markdown": generate_markdown, "docx": generate_docx, "pdf": generate_pdf}


def _export(proposal_id: UUID, session, kind: str, force: bool):
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    started, timing = time.perf_counter(), []
    token = gate.check_timing.set(timing)
    try:
        review_settled(session, proposal_id)
        if kind in {"pdf", "docx"} and (hold := export_hold(session, proposal)):
            raise HTTPException(status_code=409, detail=hold)
        return GENERATORS[kind](session, proposal_id, force=force)
    except ExportBlocked as blocked:
        return JSONResponse(status_code=422, content={"detail": "export blocked", "check_report": blocked.report.model_dump(mode="json")})
    except FileExistsError as exc:
        LOGGER.error("documents.export format=%s proposal=%s %s", kind, proposal_id, exc)
        raise HTTPException(status_code=500, detail="artifact name collision") from exc
    except DraftUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        gate.check_timing.reset(token)
        check_ms, findings = timing or (0, 0)
        total_ms = round((time.perf_counter() - started) * 1000)
        LOGGER.info("documents.export format=%s proposal=%s check_ms=%d render_ms=%d findings=%d",
                    kind, proposal_id, check_ms, max(total_ms - check_ms, 0), findings)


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
    except DraftUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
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
    started = time.perf_counter()
    try:
        return HTMLResponse(render_preview_html(session, proposal_id))
    except DraftUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        # One line per preview so before/after timings come from the logs (FB-32); 12-05 fills in the cache and font modes.
        LOGGER.info("documents.preview cache=none fonts=url ms=%d", round((time.perf_counter() - started) * 1000))


@router.get("", response_model=list[GeneratedDocumentRead])
def list_documents(proposal_id: UUID, session: SessionDep) -> list[GeneratedDocument]:
    return list(session.exec(select(GeneratedDocument).where(GeneratedDocument.proposal_id == proposal_id)).all())


SUPERSEDED = "This export's file was overwritten by a later export before artifacts became immutable (2026-10-20)."


@router.get("/{document_id}")
def download_document(proposal_id: UUID, document_id: UUID, session: SessionDep) -> Response:
    document = session.get(GeneratedDocument, document_id)
    if document is None or document.proposal_id != proposal_id:
        raise HTTPException(status_code=404, detail="Document not found")
    if document.superseded_by is not None:  # its file holds the later export's content (0006_document_artifacts)
        return JSONResponse(status_code=410,
                            content={"detail": SUPERSEDED, "superseded_by": str(document.superseded_by)})
    try:
        path = document_storage.resolve(document.storage_key, session.get(Proposal, proposal_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Document file not found") from None
    if not file_store.materialize(path):
        raise HTTPException(status_code=404, detail="Document file not found")
    if document.format == "pdf":
        return FileResponse(
            path,
            filename=document.filename,
            media_type="application/pdf",
            content_disposition_type="inline",
        )
    return FileResponse(path, filename=document.filename)
