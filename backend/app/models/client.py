from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel


# Deal-source bookkeeping that never goes to an LLM: the writer prompt and the review packet leave these out.
CLIENT_INTERNAL_FIELDS = frozenset({"source", "source_id", "organization_id", "membership_id"})


class Client(SQLModel, table=True):
    # What proposal's (organization_id, client_id) key points at.
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_client_organization_id_id"),
        UniqueConstraint("organization_id", "membership_id", "id", name="uq_client_membership_id"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    # The organization of the shared `core` schema this client belongs to (alembic 0021, app/core/tenancy.py). Null
    # where sign-in is off: there is one tenant and no `core`. No foreign key, for the same reason.
    organization_id: UUID | None = Field(default=None, index=True)
    membership_id: UUID | None = Field(default=None, index=True)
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
    industry: str | None = None
    website: str | None = None
    location: str | None = None
    known_context: str | None = None
    logo_path: str | None = None
    # Nullable since alembic 0027 (None: the organization default billing rate). New clients keep 125 until the
    # billing-rate resolver reads the default (settings step 5, Tasks 3 and 4).
    billing_rate: float | None = 125
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
