"""Third-party integrations. Currently: Fireflies.ai meeting import."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.api.deps import SessionDep
from app.models import Proposal
from app.services.fireflies_service import FirefliesError, get_meeting, list_recent_meetings
from app.services.transcript_service import TRANSCRIPT_MAX_CHARS, store_transcript

router = APIRouter(prefix="/integrations/fireflies", tags=["integrations"])


class FirefliesImportRequest(BaseModel):
    proposal_id: UUID
    transcript_id: str


@router.get("/meetings")
def fireflies_meetings(
    limit: int = Query(default=10, ge=1, le=50),
    keyword: str | None = None,
    mine: bool | None = None,
) -> list[dict]:
    """List recent Fireflies meetings, newest first."""
    try:
        return list_recent_meetings(limit, mine=mine, keyword=keyword)
    except FirefliesError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/meetings/{transcript_id}")
def fireflies_meeting(transcript_id: str) -> dict:
    """Fetch one Fireflies meeting with its summary and full transcript text."""
    try:
        return get_meeting(transcript_id)
    except FirefliesError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/import")
def fireflies_import(payload: FirefliesImportRequest, session: SessionDep) -> dict:
    """Import a Fireflies meeting as a transcript on a proposal.

    Fetches the meeting transcript text and stores it against the proposal so it can be analyzed
    or fed to the proposal writer. Returns the stored transcript id and the imported text.
    """
    if session.get(Proposal, payload.proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        meeting = get_meeting(payload.transcript_id)
    except FirefliesError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    text = meeting.get("transcript_text") or ""
    if len(text) > TRANSCRIPT_MAX_CHARS:
        raise HTTPException(422, f"The transcript exceeds {TRANSCRIPT_MAX_CHARS:,} characters.")
    if not text.strip():
        raise HTTPException(status_code=422, detail="Meeting has no transcript text to import.")

    transcript = store_transcript(
        session,
        payload.proposal_id,
        text,
        filename=f"fireflies-{payload.transcript_id}.txt",
    )
    return {
        "transcript_id": str(transcript.id),
        "fireflies_id": payload.transcript_id,
        "title": meeting.get("title"),
        "filename": transcript.filename,
        "characters": len(text),
        "transcript_text": text,
    }
