from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class CampaignCreate(BaseModel):
    name: str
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
    variant: str = "hoyack_consultative"
    thunderstaff_defaults_json: str = "{}"
    is_active: bool = True
    kind: str = "campaign"
    offering_key: str | None = None
    match_criteria_json: str = "{}"
    planning_json: str = "{}"
    structure_json: str = "{}"
    review_gate_default: bool = False


class CampaignUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    philosophy: str | None = None
    tools_json: str | None = None
    workflow_schema_json: str | None = None
    pricing_schema_json: str | None = None
    voice_and_tone: str | None = None
    win_themes_json: str | None = None
    target_client_profile: str | None = None
    default_deliverables_json: str | None = None
    default_exclusions_json: str | None = None
    default_pricing_table_json: str | None = None
    default_pricing_method: str | None = None
    default_billing_rate: float | None = None
    variant: str | None = None
    thunderstaff_defaults_json: str | None = None
    is_active: bool | None = None
    kind: str | None = None
    offering_key: str | None = None
    match_criteria_json: str | None = None
    planning_json: str | None = None
    structure_json: str | None = None
    review_gate_default: bool | None = None


class CampaignRead(CampaignCreate):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    created_at: datetime
    updated_at: datetime
