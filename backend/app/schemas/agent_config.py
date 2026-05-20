from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class AgentConfigCreate(BaseModel):
    name: str
    agent_key: str
    description: str | None = None
    settings_json: str = "{}"
    is_active: bool = True


class AgentConfigUpdate(BaseModel):
    name: str | None = None
    agent_key: str | None = None
    description: str | None = None
    settings_json: str | None = None
    is_active: bool | None = None


class AgentConfigRead(AgentConfigCreate):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    created_at: datetime
    updated_at: datetime
