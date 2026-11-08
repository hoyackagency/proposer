# backend/app/models/engine_run.py
import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from sqlalchemy import event
from sqlmodel import Field, Relationship, SQLModel

from app.models.estimation_evidence import ImmutablePayloadError, changed_attrs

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
    baseline_id: UUID | None = Field(default=None, foreign_key="estimate_baseline.id", ondelete="SET NULL")
    schema_version: int = 1  # new runs write 2
    inputs_sha256: str | None = None
    outputs_sha256: str | None = None
    artifacts_json: str | None = None
    artifacts_sha256: str | None = None  # sha256 over versions_json + artifacts_json (schema 2 runs since R10)
    legacy_evidence_status: str = "not_assessed"  # new runs write "assessed"

    proposal: Optional["Proposal"] = Relationship(back_populates="engine_runs")

    @property
    def inputs(self) -> dict:
        return json.loads(self.inputs_json)

    @property
    def outputs(self) -> dict:
        return json.loads(self.outputs_json)


_IMMUTABLE = ("inputs_json", "outputs_json", "versions_json", "inputs_sha256", "outputs_sha256", "artifacts_json",
              "artifacts_sha256")


@event.listens_for(EngineRun, "before_update")
def _run_payload_is_immutable(mapper, connection, target) -> None:
    """Payload columns are set before the first INSERT only; ``adopted`` stays mutable (audited selection metadata)."""
    changed = changed_attrs(target, _IMMUTABLE)
    if changed:
        raise ImmutablePayloadError(f"engine run payload is immutable after insert: {changed}")
