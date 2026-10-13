from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ClientCreate(BaseModel):
    company_name: str
    contact_name: str | None = None
    contact_email: str | None = None
    contact_title: str | None = None
    address: str | None = None
    legal_name: str | None = None
    entity_type: str | None = None
    formation_jurisdiction: str | None = None
    industry: str | None = None
    website: str | None = None
    location: str | None = None
    known_context: str | None = None
    logo_path: str | None = None
    billing_rate: float = 125


class ClientUpdate(BaseModel):
    company_name: str | None = None
    contact_name: str | None = None
    contact_email: str | None = None
    contact_title: str | None = None
    address: str | None = None
    legal_name: str | None = None
    entity_type: str | None = None
    formation_jurisdiction: str | None = None
    industry: str | None = None
    website: str | None = None
    location: str | None = None
    known_context: str | None = None
    logo_path: str | None = None
    billing_rate: float | None = None


class ClientRead(ClientCreate):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    created_at: datetime
    updated_at: datetime
