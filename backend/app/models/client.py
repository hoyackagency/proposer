from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel


# Deal-source bookkeeping that never goes to an LLM: the writer prompt and the review packet leave these out.
CLIENT_INTERNAL_FIELDS = frozenset({"source", "source_id", "account_id"})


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
    # Where the deal came from (spec 2026-10-18-ws17): upwork, hubspot, campaign, referral, direct, other (free text),
    # and the Upwork job number, HubSpot record id or campaign id.
    source: str | None = None
    source_id: str | None = None
    # The company in the shared core.accounts table (NRST-17). The foreign key is in migration 0011 only: core belongs
    # to northstar-spine and is not in this metadata.
    account_id: UUID | None = Field(default=None, index=True)
    industry: str | None = None
    website: str | None = None
    location: str | None = None
    known_context: str | None = None
    logo_path: str | None = None
    billing_rate: float = 125
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
