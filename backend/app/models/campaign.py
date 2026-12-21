from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Index, Text, text
from sqlmodel import Field, SQLModel


class Campaign(SQLModel, table=True):
    __table_args__ = (
        Index("uq_campaign_org_offering_key", "organization_id", "offering_key", unique=True),
        Index(
            "uq_campaign_local_offering_key", "offering_key", unique=True,
            postgresql_where=text("organization_id IS NULL"),
            sqlite_where=text("organization_id IS NULL"),
        ),
    )

    organization_id: UUID | None = None
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    name: str = Field(index=True)
    description: str | None = None
    philosophy: str | None = None
    tools_json: str = "[]"
    workflow_schema_json: str = "{}"
    pricing_schema_json: str = "{}"
    voice_and_tone: str | None = None
    win_themes_json: str = "[]"
    target_client_profile: str | None = None
    default_deliverables_json: str = "[]"
    default_exclusions_json: str = "[]"
    default_pricing_table_json: str = "[]"
    default_pricing_method: str = "auto"
    default_billing_rate: float = 125
    variant: str = Field(default="hoyack_consultative", index=True)
    thunderstaff_defaults_json: str = "{}"
    is_active: bool = True
    # Offerings (migration 0016): a line of business is a campaign with kind="offering" plus a validated profile.
    kind: str = Field(default="campaign", index=True)
    offering_key: str | None = None
    match_criteria_json: str = "{}"
    planning_json: str = "{}"
    structure_json: str = "{}"
    review_gate_default: bool = False
    # An offering's default contracts (phase 13, migration 0040): a JSON list of contract ids in order. None follows the
    # workspace's "include on new proposals" contracts; [] means none.
    default_contract_ids_json: str | None = Field(default=None, sa_type=Text)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
