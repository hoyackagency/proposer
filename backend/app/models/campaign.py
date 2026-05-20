from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel


class Campaign(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    name: str = Field(index=True)
    description: str | None = None
    philosophy: str | None = None
    tools_json: str = "[]"
    workflow_schema_json: str = "{}"
    pricing_schema_json: str = "{}"
    default_pricing_method: str = "auto"
    default_billing_rate: float = 125
    is_active: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
