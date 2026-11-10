"""Immutable sensitivity comparisons between a complete base run and a materialized scenario run (alembic 0014)."""

import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Text, event
from sqlmodel import Column, Field, SQLModel

from app.models.estimation_evidence import ImmutablePayloadError


def _now() -> datetime:
    return datetime.now(timezone.utc)


class EstimateComparison(SQLModel, table=True):
    __tablename__ = "estimate_comparison"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    base_run_id: UUID = Field(foreign_key="engine_run.id", ondelete="CASCADE", index=True)
    scenario_run_id: UUID = Field(foreign_key="engine_run.id", ondelete="CASCADE", unique=True)
    row_id: str
    driver_json: str = Field(sa_column=Column(Text, nullable=False))
    delta_json: str = Field(sa_column=Column(Text, nullable=False))
    driver_sha256: str
    delta_sha256: str
    base_run_sha256: str
    scenario_run_sha256: str
    channel: str = "system"
    created_at: datetime = Field(default_factory=_now)

    @property
    def driver(self) -> dict:
        return json.loads(self.driver_json)

    @property
    def delta(self) -> dict:
        return json.loads(self.delta_json)


@event.listens_for(EstimateComparison, "before_update")
def _comparison_is_immutable(mapper, connection, target) -> None:
    raise ImmutablePayloadError("an estimate comparison is immutable; create a new comparison instead")
