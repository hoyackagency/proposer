"""One row per proposal generation that counts against an organization's plan (alembic 0030, kind: 0031, NRST-121).

A row is written when a proposal write or a section regeneration produces a draft (app.services.generation_usage.record).
A proposal's earliest row starts it; its later rows are its revisions (see that module).

The row keeps the ids of the proposal and of the writer run without a foreign key, and the attribute is
``written_proposal_id``, not ``proposal_id``, both on purpose: a row must outlive its proposal (deleting a proposal
must not hand the generation back), and a table with a ``proposal_id`` is filtered by the caller's visible proposals
(app.core.tenancy), which would hide a private draft's generation from the rest of its organization's count.
"""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Column, Index, Text
from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class GenerationUsage(SQLModel, table=True):
    __tablename__ = "generation_usage"
    __table_args__ = (
        Index("ix_generation_usage_organization_created", "organization_id", "created_at"),
        # 0031: a proposal's rows (revisions, whether it has started) and its earliest row (the month it started in).
        Index("ix_generation_usage_written_proposal_created", "written_proposal_id", "created_at"),
        CheckConstraint("kind IN ('write', 'section')", name="ck_generation_usage_kind"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID  # the proposal's organization when it was written; no key (core is another schema)
    membership_id: UUID | None = None  # the member whose private draft it was, if it was one
    written_proposal_id: UUID  # no key: the row stays when the proposal is deleted
    agent_run_id: UUID = Field(unique=True)  # the writer run that produced the draft; one row per run
    # 'write' (a full proposal write, the generations the plan limits) or 'section' (a section regeneration)
    kind: str = Field(default="write", sa_column=Column(Text, nullable=False, server_default="write"))
    created_at: datetime = Field(default_factory=_now)
