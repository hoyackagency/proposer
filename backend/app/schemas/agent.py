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
