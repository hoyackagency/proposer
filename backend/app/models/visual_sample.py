"""Short-lived settings previews, independent of proposals and document assets."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Index, LargeBinary, Text, UniqueConstraint, text
from sqlmodel import Field, SQLModel


def now() -> datetime:
    return datetime.now(UTC)


class VisualSample(SQLModel, table=True):
    __tablename__ = "visual_sample"
    __table_args__ = (
        UniqueConstraint("organization_id", "membership_id", "request_key", name="uq_visual_sample_request"),
        Index("uq_visual_sample_active", "organization_id", "membership_id", unique=True,
              sqlite_where=text("status IN ('queued','running')"),
              postgresql_where=text("status IN ('queued','running')")),
        Index("ix_visual_sample_work", "status", "next_check"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID
    membership_id: UUID
    request_key: UUID
    fingerprint: str
    status: str = "queued"
    model: str
    prompt: str | None = Field(default=None, sa_type=Text)
    job_id: str | None = None
    image: bytes | None = Field(default=None, sa_type=LargeBinary)
    error: str | None = None
    created_at: datetime = Field(default_factory=now, sa_type=DateTime(timezone=True), index=True)
    next_check: datetime = Field(default_factory=now, sa_type=DateTime(timezone=True))
