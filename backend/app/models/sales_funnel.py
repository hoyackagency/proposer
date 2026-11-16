"""A signed discovery handoff from Sales-Funnel-Hub and the proposal it started."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Index, Text, UniqueConstraint
from sqlmodel import Field, SQLModel


class SalesFunnelHandoff(SQLModel, table=True):
    __tablename__ = "sales_funnel_handoff"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_sales_funnel_handoff_organization_idempotency",
        ),
        UniqueConstraint(
            "organization_id",
            "source_id",
            "submission_revision",
            name="uq_sales_funnel_handoff_organization_revision",
        ),
        Index("ix_sales_funnel_handoff_organization_source", "organization_id", "source_id"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    idempotency_key: str = Field(max_length=255)
    source_id: str
    organization_id: str
    submission_revision: int
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", unique=True)
    write_job_id: UUID = Field(foreign_key="write_job.id", ondelete="CASCADE", unique=True)
    brief_json: str = Field(sa_type=Text)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
