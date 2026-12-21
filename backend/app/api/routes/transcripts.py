from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from sqlmodel import func, select

from app.api.deps import SessionDep
from app.models import Proposal, Transcript
from app.schemas.qa import QARecordRead
from app.services.import_service import pdf_text
from app.services.transcript_service import (
    TRANSCRIPT_MAX_CHARS,
    extract_qa_from_transcript,
    store_transcript,
)
from app.services.upload_guard import MAX_UPLOAD_BYTES, decode_utf8_text, read_word

router = APIRouter(prefix="/proposals/{proposal_id}/transcripts", tags=["transcripts"])

TRANSCRIPT_MAX_BYTES = MAX_UPLOAD_BYTES  # the request body is capped just above this (app.api.body_limit)


def _transcript_text(filename: str, data: bytes) -> str:
    """A transcript file's text, through the shared upload guard: a Word file or PDF is read in the limited parse child
    with strict overflow handling. Other files must be UTF-8 text."""
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        return pdf_text(data, max_chars=TRANSCRIPT_MAX_CHARS)
    if suffix == ".docx":
        return read_word(data, mode="docx_text", max_chars=TRANSCRIPT_MAX_CHARS)["text"].replace("\x00", "").strip()
    if len(data) > 4 * TRANSCRIPT_MAX_CHARS + 3:
        raise ValueError(f"The transcript exceeds {TRANSCRIPT_MAX_CHARS:,} characters.")
    return decode_utf8_text(data)


@router.post("")
def upload_transcript(
    proposal_id: UUID,
    session: SessionDep,
    file: UploadFile | None = File(default=None),
    content: str | None = Form(default=None),
) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    text = content.replace("\x00", "") if content else content
    filename = None
    if file is not None:
        filename = file.filename
        data = file.file.read(TRANSCRIPT_MAX_BYTES + 1)  # at most one byte past the limit is read
        if len(data) > TRANSCRIPT_MAX_BYTES:
            raise HTTPException(status_code=413, detail="The transcript file is larger than 25 MB. Upload a smaller file.")
        try:
            text = _transcript_text(filename or "transcript.txt", data)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    if text and len(text) > TRANSCRIPT_MAX_CHARS:
        raise HTTPException(422, f"The transcript exceeds {TRANSCRIPT_MAX_CHARS:,} characters.")
    if not text:
        raise HTTPException(status_code=400, detail="Transcript content is required")
    transcript = store_transcript(session, proposal_id, text, filename)
    return {"id": transcript.id, "filename": transcript.filename}


@router.post("/analyze", response_model=list[QARecordRead])
def analyze_latest_transcript(proposal_id: UUID, session: SessionDep):
    latest = session.exec(
        select(Transcript.id, func.length(Transcript.content)).where(Transcript.proposal_id == proposal_id)
        .order_by(Transcript.created_at.desc(), Transcript.id.desc()).limit(1)
    ).first()
    if latest is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    if latest[1] > TRANSCRIPT_MAX_CHARS:
        raise HTTPException(422, "Please split this transcript into smaller files before analysis.")
    transcript = session.get(Transcript, latest[0])
    if transcript is None or transcript.proposal_id != proposal_id:
        raise HTTPException(404, "Transcript not found")
    return extract_qa_from_transcript(session, proposal_id, transcript)


@router.get("/{transcript_id}")
def get_transcript(proposal_id: UUID, transcript_id: UUID, session: SessionDep) -> Transcript:
    transcript = session.get(Transcript, transcript_id)
    if transcript is None or transcript.proposal_id != proposal_id:
        raise HTTPException(status_code=404, detail="Transcript not found")
    return transcript
