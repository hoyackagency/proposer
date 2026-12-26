import logging
import shutil
import tempfile
import time
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from sqlmodel import select

from app.api.deps import SessionDep
from app.core.auth import Caller, Principal
from app.models import GeneratedDocument, Proposal
from app.schemas.document import GeneratedDocumentRead
from app.services import file_store, offers, preview_cache
from app.services.document_service import DraftUnavailable, generate_docx, generate_markdown, generate_pdf

from app.services import document_storage
from app.services.adversarial.service import delivery_guard
from app.services.export_check import gate
from app.services.visuals.automatic import export_hold
from app.services.export_check.model import ExportBlocked
from app.services.offers import OfferRefused
from app.services.proposal_writer_service import lock_proposal_drafts

LOGGER = logging.getLogger(__name__)


def review_settled(session, proposal_id):
    """409 only while the latest draft's one-time adversarial review is in progress."""
    try:
        delivery_guard(session, proposal_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


router = APIRouter(prefix="/proposals/{proposal_id}/documents", tags=["documents"])


def _person_makes_copy(proposal_id: UUID, session: SessionDep, principal: Principal | None = Caller) -> None:
    offers.require_person(session.get(Proposal, proposal_id), principal, offers.PERSON_EXPORTS)


PersonMakesCopy = Depends(_person_makes_copy)


GENERATORS = {"markdown": generate_markdown, "docx": generate_docx, "pdf": generate_pdf}


def _export(proposal_id: UUID, session, kind: str, force: bool, without_cover: bool = False,
            principal: Principal | None = None):
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    started, timing = time.perf_counter(), []
    token = gate.check_timing.set(timing)
    try:
        review_settled(session, proposal_id)
        # One writer of the draft at a time, from before the draft is read to the save of the file's row (gate.finish
        # commits both): the automatic review's end waits for this export, then sees its file and keeps its changes
        # for a press. Without it the review could put them in while the file was being made, and the file would
        # hold the older text unmarked. A save of prices or text waits for the seconds an export takes.
        lock_proposal_drafts(session, proposal_id)
        # Nothing read before the lock is used after it: the proposal and its lines are read again, as a save of the
        # prices reads them (price_table.locked), and who may make the client's copy and whether the draft is being
        # written are asked again. A proposal sent, priced or accepted while this export waited is the one exported.
        proposal = session.get(Proposal, proposal_id, populate_existing=True)
        if proposal is None:
            raise HTTPException(status_code=404, detail="Proposal not found")
        session.expire(proposal, ["quote_lines"])
        review_settled(session, proposal_id)
        offers.require_person(proposal, principal, offers.PERSON_EXPORTS)
        if kind in {"pdf", "docx"} and not without_cover and (hold := export_hold(session, proposal)):
            return JSONResponse(status_code=409, content={"detail": hold, "code": "cover_not_ready"})
        return GENERATORS[kind](session, proposal_id, force=force)
    except ExportBlocked as blocked:
        return JSONResponse(status_code=422, content={"detail": "export blocked", "check_report": blocked.report.model_dump(mode="json")})
    except FileExistsError as exc:
        LOGGER.error("documents.export format=%s proposal=%s %s", kind, proposal_id, exc)
        raise HTTPException(status_code=500, detail="artifact name collision") from exc
    except OfferRefused as refused:  # with its code (`proposal_expired`), so a page can offer the way out beside the sentence
        return JSONResponse(status_code=409, content={"detail": str(refused), "code": refused.code})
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


@router.post("/docx", dependencies=[PersonMakesCopy], response_model=GeneratedDocumentRead)
def create_docx(proposal_id: UUID, session: SessionDep, force: bool = False, without_cover: bool = False,
                principal: Principal | None = Caller):
    return _export(proposal_id, session, "docx", force, without_cover, principal=principal)


@router.post("/markdown", dependencies=[PersonMakesCopy], response_model=GeneratedDocumentRead)
def create_markdown(proposal_id: UUID, session: SessionDep, force: bool = False,
                    principal: Principal | None = Caller):
    return _export(proposal_id, session, "markdown", force, principal=principal)


@router.post("/pdf", dependencies=[PersonMakesCopy], response_model=GeneratedDocumentRead)
def create_pdf(proposal_id: UUID, session: SessionDep, force: bool = False, without_cover: bool = False,
               principal: Principal | None = Caller):
    return _export(proposal_id, session, "pdf", force, without_cover, principal=principal)


@router.post("/check")
def check_document(proposal_id: UUID, session: SessionDep, format: Literal["markdown", "docx", "pdf"]) -> dict:
    """Dry run: render into a temporary directory, return the check report, persist nothing."""
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    directory = Path(tempfile.mkdtemp(prefix="export-check-"))
    try:
        record = GENERATORS[format](session, proposal_id, output_dir=directory, persist=False)
    except (DraftUnavailable, OfferRefused) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    return record.check_report

PREVIEW_CACHE_CONTROL = "private, no-cache"


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    tags = [tag.strip() for tag in if_none_match.split(",")]
    return "*" in tags or etag in (tag[2:] if tag.startswith("W/") else tag for tag in tags)


@router.get("/preview", response_class=HTMLResponse)
def preview_document(proposal_id: UUID, session: SessionDep, fonts: Literal["url", "data"] = "url",
                     if_none_match: str | None = Header(default=None)) -> Response:
    """The preview HTML (FB-32): from the disk cache when nothing it reads has changed, with an ETag; 304 to a matching
    If-None-Match without a render. fonts=data embeds the fonts (the web's sandboxed frame); the default links them."""
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    started, state = time.perf_counter(), "miss"
    try:
        # The fingerprint first: a fresh entry answers 304 or the cached HTML without rendering.
        html, _key, state = preview_cache.lookup(session, proposal_id, fonts)
        if html is None:
            html, etag, state = preview_cache.preview_html(session, proposal_id, fonts)
        else:
            etag = preview_cache.etag_of(html)
        headers = {"ETag": etag, "Cache-Control": PREVIEW_CACHE_CONTROL}
        if _etag_matches(if_none_match, etag):
            return Response(status_code=304, headers=headers)
        return HTMLResponse(html, headers=headers)
    except (DraftUnavailable, OfferRefused) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        # One line per preview, so before/after timings and cache states come from the logs (FB-32).
        LOGGER.info("documents.preview cache=%s fonts=%s ms=%d", state, fonts, round((time.perf_counter() - started) * 1000))


@router.get("", response_model=list[GeneratedDocumentRead])
def list_documents(proposal_id: UUID, session: SessionDep) -> list[GeneratedDocumentRead]:
    from app.services.adversarial.service import made_before_review_end, review_spans

    spans = review_spans(session, proposal_id)
    return [GeneratedDocumentRead.model_validate(d).model_copy(update={"before_review_end": made_before_review_end(d.created_at, spans)})
            for d in session.exec(select(GeneratedDocument).where(GeneratedDocument.proposal_id == proposal_id)).all()]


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
