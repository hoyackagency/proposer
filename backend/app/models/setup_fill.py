"""A private setup proposal. Raw inputs are transient and never part of the read model."""
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import JSON, DateTime, LargeBinary, Text
from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(UTC)


class SetupFill(SQLModel, table=True):
    __tablename__ = "setup_fill"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID = Field(index=True)
    membership_id: UUID = Field(index=True)
    status: str = Field(max_length=20)
    path: str = Field(max_length=20)
    source_kind: str = Field(max_length=20)
    source_name: str | None = Field(default=None, max_length=200)
    source_sha256: str = Field(max_length=64)
    source_chars: int
    source_text: str | None = Field(default=None, sa_type=Text)
    scope: list[str] = Field(default_factory=list, sa_type=JSON)
    result_json: dict = Field(default_factory=dict, sa_type=JSON)
    warnings: list[str] = Field(default_factory=list, sa_type=JSON)
    error: str | None = Field(default=None, max_length=500)
    attempts: int = 0
    waiting_since: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    started_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    finished_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    applied_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    apply_result_json: dict | None = Field(default=None, sa_type=JSON)
    attachment: bytes | None = Field(default=None, sa_type=LargeBinary)
    attachment_type: str | None = Field(default=None, max_length=40)
    created_at: datetime = Field(default_factory=_now, sa_type=DateTime(timezone=True))
    updated_at: datetime = Field(default_factory=_now, sa_type=DateTime(timezone=True))
