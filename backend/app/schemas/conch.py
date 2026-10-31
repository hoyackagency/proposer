"""Response models for the Conch integration routes."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ConchCapabilitiesResponse(BaseModel):
    enabled: bool
    ok: bool
    error: str | None = None
    max_upload_bytes: int | None = None
    approval_required: bool | None = None


class ConchEvent(BaseModel):
    """A Conch callback body (guide section 5). No transcript text ever travels in it."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    event_id: UUID
    event: Literal["transcript.ready", "job.completed", "job.failed", "job.cancelled", "job.interrupted"]
    job_id: UUID
    attempt: int = Field(ge=0, le=10_000)
    external_id: UUID
    status: str = Field(max_length=32)
    occurred_at: datetime
    transcript_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    transcript_url: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def _revision_matches_event(self) -> "ConchEvent":
        if self.event == "transcript.ready":
            if self.transcript_revision is None or self.attempt < 1:
                raise ValueError("transcript.ready needs transcript_revision and attempt >= 1")
        elif self.transcript_revision is not None:
            raise ValueError("terminal events must not carry transcript_revision")
        return self
