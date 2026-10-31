"""Response models for the Conch integration routes."""

from pydantic import BaseModel


class ConchCapabilitiesResponse(BaseModel):
    enabled: bool
    ok: bool
    error: str | None = None
    max_upload_bytes: int | None = None
    approval_required: bool | None = None
