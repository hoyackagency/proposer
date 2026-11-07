"""Independent estimate checks and reconciliations (alembic 0012, MET-07). Both tables are append-only."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Text, event
from sqlmodel import Column, Field, SQLModel

from app.models.estimation_evidence import ImmutablePayloadError


def _now() -> datetime:
    return datetime.now(timezone.utc)


class EstimateCheck(SQLModel, table=True):
    """One separately authored check of a run's estimate; ``primary_p50_hours`` is what it was compared against."""

    __tablename__ = "estimate_check"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    run_id: UUID = Field(foreign_key="engine_run.id", ondelete="CASCADE", index=True)
    method: str
    author: str
    authored_independently: bool
    shared_inputs_json: str = "[]"
    independence: str  # independent | dependent
    payload_json: str = Field(sa_column=Column(Text, nullable=False))
    payload_sha256: str
    total_hours: str
    primary_p50_hours: str
    divergence: str
    threshold: str
    status: str  # within_threshold | divergent
    channel: str = "system"
    created_at: datetime = Field(default_factory=_now)


class EstimateCheckReconciliation(SQLModel, table=True):
    __tablename__ = "estimate_check_reconciliation"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    check_id: UUID = Field(foreign_key="estimate_check.id", ondelete="CASCADE", index=True)
    explanation: str = Field(sa_column=Column(Text, nullable=False))
    action: str  # accept_primary | revise_primary | accept_check_conditional
    channel: str = "system"
    created_at: datetime = Field(default_factory=_now)


@event.listens_for(EstimateCheck, "before_update")
def _check_is_immutable(mapper, connection, target) -> None:
    raise ImmutablePayloadError("an estimate check is immutable; record a new check instead")


@event.listens_for(EstimateCheckReconciliation, "before_update")
def _reconciliation_is_immutable(mapper, connection, target) -> None:
    raise ImmutablePayloadError("a check reconciliation is immutable; record a new one instead")
