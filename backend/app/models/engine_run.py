# backend/app/models/engine_run.py
import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.proposal import Proposal


class EngineRun(SQLModel, table=True):
    """One immutable estimate-and-price run of a proposal (WS3a). Corrections are new runs."""

    __tablename__ = "engine_run"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: str = "mcp"
    status: str
    reason: str | None = None
    inputs_json: str
    outputs_json: str
    versions_json: str
    adopted: bool = False

    proposal: Optional["Proposal"] = Relationship(back_populates="engine_runs")

    @property
    def inputs(self) -> dict:
        return json.loads(self.inputs_json)

    @property
    def outputs(self) -> dict:
        return json.loads(self.outputs_json)
