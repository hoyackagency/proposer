"""Conch integration routes (capability preflight; recording and source routes arrive in later tasks)."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from app.core.db import get_session

from app.core.auth import Caller, is_internal
from app.core.config import get_settings
from app.schemas.conch import ConchCapabilitiesResponse, ConchEvent
from app.services import conch_client, conch_events
from app.services.conch_signature import CallbackRejected, verify_conch_signature

router = APIRouter(prefix="/integrations/conch", tags=["conch"])


@router.get("/capabilities", response_model=ConchCapabilitiesResponse, dependencies=[Caller])
def conch_capabilities(request: Request) -> ConchCapabilitiesResponse:
    """Read-only preflight. Disabled means no HTTP call; unreachable or incompatible is ok=false, never an error.
    A client or partner workspace is told the feature is off: meeting recordings are internal-only (OD-6)."""
    settings = get_settings()
    principal = getattr(request.state, "principal", None)
    if principal is not None and not is_internal(principal.organization_id):
        return ConchCapabilitiesResponse(enabled=False, ok=False,
                                         error="Meeting recordings are not available for this workspace")
    if not settings.conch_enabled:
        return ConchCapabilitiesResponse(enabled=False, ok=False, error="Meeting recordings are not switched on yet.")
    result = conch_client.preflight(conch_client.get_conch_client(), settings)
    return ConchCapabilitiesResponse(
        enabled=True,
        ok=result.ok,
        error=result.error,
        max_upload_bytes=result.max_upload_bytes,
        approval_required=result.approval_required,
    )


MAX_CALLBACK_BYTES = 64 * 1024


async def _read_bounded(request: Request) -> bytes:
    """Accumulate the body, refusing before buffering past the cap."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_CALLBACK_BYTES:
            raise HTTPException(status_code=413, detail="Callback body too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _single_header(request: Request, name: str) -> str:
    values = request.headers.getlist(name)
    if len(values) != 1:
        raise HTTPException(status_code=400, detail=f"Exactly one {name} header is required")
    return values[0]


@router.post("/events", status_code=204)
async def receive_event(request: Request, session: Session = Depends(get_session)) -> Response:
    """Signed Conch callback: verify, validate, commit to the inbox, answer 204. Never calls Conch or the writer."""
    settings = get_settings()
    secret = settings.conch_callback_secret
    if not settings.conch_enabled or not secret:
        raise HTTPException(status_code=503, detail="Conch callbacks are not enabled")
    raw = await _read_bounded(request)
    event_header = _single_header(request, "X-Conch-Event-ID")
    timestamp = _single_header(request, "X-Conch-Timestamp")
    signature = _single_header(request, "X-Conch-Signature")
    try:
        verify_conch_signature(raw, timestamp, signature, secret)
    except CallbackRejected as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    try:
        event = ConchEvent.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(status_code=400, detail="Invalid callback payload") from None
    if event_header != str(event.event_id):
        raise HTTPException(status_code=400, detail="Event id header does not match payload")
    try:
        # Synchronous database work: off the event loop (only the bounded body read above stays async).
        await run_in_threadpool(conch_events.record_event, session, service_id=settings.conch_service_id, raw=raw,
                                event=event)
    except CallbackRejected as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Callback could not be stored; retry") from None
    return Response(status_code=204)
