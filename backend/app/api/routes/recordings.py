"""Recording submissions for a proposal (guide §3, §4, §8): held upload, list, approve-and-start, cancel, retry, reconcile.

Only POST .../start calls Conch start (with the observed attempt and approved: true), and only POST .../retry calls
Conch retry. A disabled or unreachable Conch answers 503 here and leaves every other Proposer route working.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app.api.deps import SessionDep
from app.core.config import get_settings
from app.models import Proposal
from app.models.conch import ConchSubmission
from app.schemas.conch import RecordingRead, StartRecording
from app.services import conch_client, conch_inbox_worker, conch_submissions
from app.services.conch_client import ConchClient
from app.services.conch_submissions import RecordingError

router = APIRouter(prefix="/proposals/{proposal_id}/recordings", tags=["recordings"])

# Multipart framing and the small text fields around the file; the file itself is bounded exactly while spooling.
MULTIPART_ALLOWANCE = 64 * 1024
T = TypeVar("T")


class _BodyTooLarge(Exception):
    """The request body passed the cap while it was being read."""


def _bounded_receive(receive, cap: int):
    total = 0

    async def bounded():
        nonlocal total
        message = await receive()
        if message.get("type") == "http.request":
            total += len(message.get("body", b""))
            if total > cap:
                raise _BodyTooLarge()
        return message

    return bounded


def _enabled_client() -> ConchClient:
    if not get_settings().conch_enabled:
        raise HTTPException(status_code=503, detail="Conch integration is disabled")
    return conch_client.get_conch_client()


def _call(session: SessionDep, fn: Callable[..., T], *args, **kwargs) -> T:
    try:
        return fn(session, *args, **kwargs)
    except RecordingError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status, detail=exc.message) from None


def _submission(session: SessionDep, proposal_id: UUID, submission_id: UUID) -> ConchSubmission:
    row = session.get(ConchSubmission, submission_id)
    if row is None or row.proposal_id != proposal_id:
        raise HTTPException(status_code=404, detail="Recording not found")
    return row


def _text(form, name: str) -> str | None:
    value = form.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"{name} must be text")
    return value.strip() or None


def _upload_sync(session: SessionDep, proposal_id: UUID, form, client: ConchClient, limit: int) -> tuple[RecordingRead, int]:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise HTTPException(status_code=422, detail="A recording file is required")
    hint = _text(form, "speaker_count_hint")
    try:
        speakers = int(hint) if hint is not None else None
    except ValueError:
        raise HTTPException(status_code=422, detail="The speaker count hint must be a whole number") from None
    row = _call(session, conch_submissions.create_submission, client, proposal_id, upload,
                title=_text(form, "title"), language_hint=_text(form, "language_hint"), speaker_count_hint=speakers,
                spool_dir=Path(get_settings().conch_spool_dir), limit_bytes=limit)
    return conch_submissions.recording_view(session, row), 202 if row.outcome == "unknown" else 201


@router.post("", response_model=RecordingRead, status_code=201)
async def upload_recording(proposal_id: UUID, request: Request, response: Response, session: SessionDep) -> RecordingRead:
    """Persist a submission (its key committed first) and relay a held upload. 202 when the outcome is unknown."""
    settings = get_settings()
    client = _enabled_client()
    # Refuse before reading a single byte of the (possibly multi-GB) body: the proposal, then Conch's availability.
    if await run_in_threadpool(session.get, Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    checked = await run_in_threadpool(conch_client.preflight, client, settings)
    if not checked.ok:
        raise HTTPException(status_code=503, detail=checked.error or "Conch is not available")
    limit = conch_submissions.upload_limit_bytes(settings, checked)
    body_cap = limit + MULTIPART_ALLOWANCE
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > body_cap:
        raise HTTPException(status_code=413, detail=f"The recording is larger than the {limit} byte limit")
    # Count the raw body as the multipart parser consumes it, so a chunked upload without Content-Length is refused
    # at the cap instead of being spooled to an unbounded temporary file first.
    bounded = Request(request.scope, receive=_bounded_receive(request.receive, body_cap))
    try:
        form = await bounded.form(max_files=1, max_fields=10)
    except _BodyTooLarge:
        raise HTTPException(status_code=413, detail=f"The recording is larger than the {limit} byte limit") from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=422, detail="The upload is not a valid multipart form") from None
    try:
        view, status = await run_in_threadpool(_upload_sync, session, proposal_id, form, client, limit)
    finally:
        await form.close()
    response.status_code = status
    return view


@router.get("", response_model=list[RecordingRead])
def list_recordings(proposal_id: UUID, session: SessionDep) -> list[RecordingRead]:
    """Durable state, active rows refreshed from Conch; a failed refresh keeps the stored state with stale=true."""
    client = conch_client.get_conch_client() if get_settings().conch_enabled else None
    return _call(session, conch_submissions.list_recordings, client, proposal_id)


@router.post("/{submission_id}/start", response_model=RecordingRead)
def start_recording(proposal_id: UUID, submission_id: UUID, body: StartRecording, session: SessionDep) -> RecordingRead:
    client = _enabled_client()
    row = _submission(session, proposal_id, submission_id)
    row = _call(session, conch_submissions.approve_and_start, client, row, body.attempt)
    return conch_submissions.recording_view(session, row)


@router.post("/{submission_id}/cancel", response_model=RecordingRead)
def cancel_recording(proposal_id: UUID, submission_id: UUID, session: SessionDep) -> RecordingRead:
    client = _enabled_client()
    row = _submission(session, proposal_id, submission_id)
    return conch_submissions.recording_view(session, _call(session, conch_submissions.cancel, client, row))


@router.post("/{submission_id}/retry", response_model=RecordingRead)
def retry_recording(proposal_id: UUID, submission_id: UUID, session: SessionDep) -> RecordingRead:
    client = _enabled_client()
    row = _submission(session, proposal_id, submission_id)
    return conch_submissions.recording_view(session, _call(session, conch_submissions.retry, client, row))


@router.post("/{submission_id}/reconcile", response_model=RecordingRead)
def reconcile_recording(proposal_id: UUID, submission_id: UUID, response: Response, session: SessionDep) -> RecordingRead:
    client = _enabled_client()
    row = _submission(session, proposal_id, submission_id)
    # Readiness events that gave up under the old transient-retry cap are retried now (read-only towards Conch).
    conch_inbox_worker.rearm_exhausted_readiness(session, row.id, datetime.now(timezone.utc))
    row = _call(session, conch_submissions.reconcile_unknown, client, row)
    if row.outcome == "unknown":
        response.status_code = 202
    return conch_submissions.recording_view(session, row)
