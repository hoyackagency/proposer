"""Proposal sources (imported transcripts, documents, notes) and the immutable definition snapshot a run was written from."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Text, UniqueConstraint
from sqlmodel import Column, Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ProposalSource(SQLModel, table=True):
    """One reviewable, selectable input. kind: conch_transcript | document | notes."""

    __table_args__ = (
        UniqueConstraint("proposal_id", "service_id", "job_id", "revision", name="uq_proposalsource_revision"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    kind: str
    title: str
    text: str = Field(sa_column=Column(Text, nullable=False))
    revision: str  # bundle revision, or sha256 of text for documents and notes
    bundle_json: str | None = Field(default=None, sa_column=Column(Text))
    service_id: str | None = None
    job_id: str | None = None
    attempt: int | None = None
    duration_seconds: float | None = None
    warnings_json: str = "[]"
    selected: bool = False
    position: int = 0
    reviewed_at: datetime | None = None
    archived: bool = False
    supersedes_id: UUID | None = Field(default=None, foreign_key="proposalsource.id", ondelete="SET NULL")
    created_at: datetime = Field(default_factory=_now)


class ProposalDefinitionSnapshot(SQLModel, table=True):
    """The composed writer input of one generation, frozen."""

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    text: str = Field(sa_column=Column(Text, nullable=False))
    manifest_json: str = Field(sa_column=Column(Text, nullable=False))
    definition_hash: str
    agent_run_id: UUID | None = Field(default=None, foreign_key="agentrun.id", ondelete="SET NULL")
    created_at: datetime = Field(default_factory=_now)
