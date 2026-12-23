from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field

LEGAL_FIELDS = ("entity_type", "formation_jurisdiction", "address")


class ClientCreate(BaseModel):
    company_name: str
    contact_name: str | None = None
    contact_email: str | None = None
    contact_title: str | None = None
    address: str | None = None
    legal_name: str | None = None
    entity_type: str | None = None
    formation_jurisdiction: str | None = None
    source: str | None = None
    source_id: str | None = None
    industry: str | None = None
    website: str | None = None
    location: str | None = None
    known_context: str | None = None
    logo_path: str | None = None
    billing_rate: float | None = Field(default=None, ge=0)  # 0: prices are not shown to this client


class ClientUpdate(BaseModel):
    company_name: str | None = None
    contact_name: str | None = None
    contact_email: str | None = None
    contact_title: str | None = None
    address: str | None = None
    legal_name: str | None = None
    entity_type: str | None = None
    formation_jurisdiction: str | None = None
    source: str | None = None
    source_id: str | None = None
    industry: str | None = None
    website: str | None = None
    location: str | None = None
    known_context: str | None = None
    logo_path: str | None = None
    billing_rate: float | None = Field(default=None, ge=0)  # 0: prices are not shown to this client


class ClientRead(ClientCreate):
    model_config = ConfigDict(from_attributes=True)

    billing_rate: float | None = None  # a stored rate is shown as it is; None means the organization default
    id: UUID
    created_at: datetime
    updated_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def legal_fields_missing(self) -> list[str]:
        """The MSA preamble fields that print generic words until the owner fills them."""
        return [name for name in LEGAL_FIELDS if not (getattr(self, name) or "").strip()]
