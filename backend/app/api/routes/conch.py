"""Conch integration routes (capability preflight; recording and source routes arrive in later tasks)."""

from fastapi import APIRouter

from app.core.config import get_settings
from app.schemas.conch import ConchCapabilitiesResponse
from app.services import conch_client

router = APIRouter(prefix="/integrations/conch", tags=["conch"])


@router.get("/capabilities", response_model=ConchCapabilitiesResponse)
def conch_capabilities() -> ConchCapabilitiesResponse:
    """Read-only preflight. Disabled means no HTTP call; unreachable or incompatible is ok=false, never an error."""
    settings = get_settings()
    if not settings.conch_enabled:
        return ConchCapabilitiesResponse(enabled=False, ok=False, error="Conch integration is disabled")
    result = conch_client.preflight(conch_client.get_conch_client(), settings)
    return ConchCapabilitiesResponse(
        enabled=True,
        ok=result.ok,
        error=result.error,
        max_upload_bytes=result.max_upload_bytes,
        approval_required=result.approval_required,
    )
