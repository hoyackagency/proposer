"""Conch transcription integration: one row per uploaded recording, and the durable inbox of signed callbacks."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Index, Text, UniqueConstraint
from sqlmodel import Column, Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ConchSubmission(SQLModel, table=True):
    """A recording sent to Conch for one proposal. proposal_ref outlives the proposal as the tombstone."""

    __table_args__ = (UniqueConstraint("service_id", "job_id", name="uq_conchsubmission_service_job"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID | None = Field(default=None, foreign_key="proposal.id", ondelete="SET NULL", index=True)
    proposal_ref: UUID
    service_id: str
    submission_key: str = Field(unique=True)
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    title: str | None = None
    language_hint: str | None = None
    speaker_count_hint: int | None = None
    spool_path: str | None = None  # the retained upload while the outcome is unknown
    outcome: str  # uploading | unknown | submitted | rejected | lost
    job_id: str | None = None
    attempt: int = 0
    remote_status: str | None = None
    execution_state: str | None = None
    approved_attempt: int | None = None
    approved_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    retry_from_attempt: int | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class ConchEventInbox(SQLModel, table=True):
    """A signature-verified callback, committed before any processing. state: pending | processed | unbound | failed | ignored."""

    __table_args__ = (
        UniqueConstraint("service_id", "event_id", name="uq_conchevent_service_event"),
        Index("ix_conchevent_state_next", "state", "next_attempt_at"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    service_id: str
    event_id: str
    event_type: str
    job_id: str
    attempt: int
    payload: str = Field(sa_column=Column(Text, nullable=False))  # the verified raw body
    payload_sha256: str
    submission_id: UUID | None = Field(default=None, foreign_key="conchsubmission.id", ondelete="SET NULL")
    state: str
    attempts: int = 0
    next_attempt_at: datetime | None = None
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    error: str | None = None
    received_at: datetime = Field(default_factory=_now)
    processed_at: datetime | None = None
