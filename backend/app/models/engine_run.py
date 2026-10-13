# backend/app/models/engine_run.py
import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel


class EngineRun(SQLModel, table=True):
    """One immutable estimate-and-price run of a proposal (WS3a). Corrections are new runs."""

    __tablename__ = "engine_run"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: str = "mcp"
    status: str
    reason: str | None = None
    inputs_json: str
    outputs_json: str
    versions_json: str
    adopted: bool = False

    @property
    def inputs(self) -> dict:
        return json.loads(self.inputs_json)

    @property
    def outputs(self) -> dict:
        return json.loads(self.outputs_json)
