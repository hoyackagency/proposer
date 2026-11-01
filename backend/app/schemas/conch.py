"""Response models for the Conch integration routes."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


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


class RecordingRead(BaseModel):
    """One recording submission as the recording panel shows it (guide section 8)."""

    id: UUID
    filename: str
    title: str | None = None
    size_bytes: int
    outcome: str
    job_id: str | None = None
    attempt: int
    remote_status: str | None = None
    execution_state: str | None = None
    approved_attempt: int | None = None
    approved_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    error: str | None = None
    stale: bool = False
    transcript_source_ids: list[UUID] = Field(default_factory=list)
    import_state: Literal["none", "pending", "imported", "failed"] = "none"
    import_error: str | None = None


class StartRecording(BaseModel):
    """Explicit approval of one observed attempt. `approved` must be the JSON literal true."""

    model_config = ConfigDict(extra="forbid")

    attempt: int = Field(ge=1, le=10_000)
    approved: Literal[True]

    @field_validator("attempt", "approved", mode="before")
    @classmethod
    def _strict(cls, value, info):
        if info.field_name == "approved" and value is not True:
            raise ValueError("approved must be true")
        if info.field_name == "attempt" and (isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError("attempt must be an integer")
        return value
