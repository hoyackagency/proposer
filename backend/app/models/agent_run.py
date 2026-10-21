from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.proposal import Proposal


class AgentRun(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    agent_name: str = Field(index=True)
    input_json: str = "{}"
    output_json: str = "{}"
    model_used: str = "deterministic-mvp"
    tokens_used: int = 0
    cost: float = 0
    status: str = Field(default="completed", index=True)
    error_message: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at: datetime | None = Field(default_factory=lambda: datetime.now(timezone.utc))

    proposal: Optional["Proposal"] = Relationship(back_populates="agent_runs")
