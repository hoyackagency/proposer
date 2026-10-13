from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel


class Client(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    company_name: str = Field(index=True)
    contact_name: str | None = None
    contact_email: str | None = None
    contact_title: str | None = None
    address: str | None = None
    # Contract details for the MSA (spec 2026-10-12-ws1).
    legal_name: str | None = None
    entity_type: str | None = None
    formation_jurisdiction: str | None = None
    industry: str | None = None
    website: str | None = None
    location: str | None = None
    known_context: str | None = None
    logo_path: str | None = None
    billing_rate: float = 125
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
