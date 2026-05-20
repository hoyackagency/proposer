from uuid import UUID

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import Proposal, Transcript
from app.schemas.qa import QARecordRead
from app.services.transcript_service import extract_qa_from_transcript, store_transcript

router = APIRouter(prefix="/proposals/{proposal_id}/transcripts", tags=["transcripts"])


@router.post("")
async def upload_transcript(
    proposal_id: UUID,
    session: SessionDep,
    file: UploadFile | None = File(default=None),
    content: str | None = Form(default=None),
) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    text = content
    filename = None
    if file is not None:
        filename = file.filename
        text = (await file.read()).decode("utf-8")
    if not text:
        raise HTTPException(status_code=400, detail="Transcript content is required")
    transcript = store_transcript(session, proposal_id, text, filename)
    return {"id": transcript.id, "filename": transcript.filename}


@router.post("/analyze", response_model=list[QARecordRead])
def analyze_latest_transcript(proposal_id: UUID, session: SessionDep):
    transcript = session.exec(
        select(Transcript).where(Transcript.proposal_id == proposal_id).order_by(Transcript.created_at.desc())
    ).first()
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    return extract_qa_from_transcript(session, proposal_id, transcript)


@router.get("/{transcript_id}")
def get_transcript(proposal_id: UUID, transcript_id: UUID, session: SessionDep) -> Transcript:
    transcript = session.get(Transcript, transcript_id)
    if transcript is None or transcript.proposal_id != proposal_id:
        raise HTTPException(status_code=404, detail="Transcript not found")
    return transcript
