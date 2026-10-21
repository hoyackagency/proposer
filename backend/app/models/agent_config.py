from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel


class AgentConfig(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("agent_key", name="uq_agentconfig_agent_key"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    name: str = Field(index=True)
    agent_key: str = Field(index=True)
    description: str | None = None
    settings_json: str = "{}"
    is_active: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
