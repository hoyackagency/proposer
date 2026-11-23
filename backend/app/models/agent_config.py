from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Index, text
from sqlmodel import Field, SQLModel


class AgentConfig(SQLModel, table=True):
    __table_args__ = (
        Index("uq_agentconfig_org_key", "organization_id", "agent_key", unique=True),
        Index(
            "uq_agentconfig_local_key", "agent_key", unique=True,
            postgresql_where=text("organization_id IS NULL"),
            sqlite_where=text("organization_id IS NULL"),
        ),
    )

    organization_id: UUID | None = None

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    name: str = Field(index=True)
    agent_key: str = Field(index=True)
    description: str | None = None
    settings_json: str = "{}"
    is_active: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
