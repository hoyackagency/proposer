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
    offering_key: str | None = Field(default=None, index=True, unique=True)
    match_criteria_json: str = "{}"
    planning_json: str = "{}"
    structure_json: str = "{}"
    review_gate_default: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
