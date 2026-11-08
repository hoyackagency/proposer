from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class AgentRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    proposal_id: UUID
    agent_name: str
    input_json: str
    output_json: str
    model_used: str
    tokens_used: int
    cost: float
    status: str
    error_message: str | None
    created_at: datetime
    completed_at: datetime | None


class WriteJobRead(BaseModel):
    """A background write (spec B1): poll GET …/agents/write-jobs/{id} until status is completed or failed."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    proposal_id: UUID
    kind: str
    status: str
    agent_run_id: UUID | None
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    # "model rotation pending" while the job is queued and a model rotation waits for the host (it starts once the
    # host has taken the rotation); otherwise None. Computed at read time.
    held: str | None = None
