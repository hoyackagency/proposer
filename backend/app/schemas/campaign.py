from datetime import datetime
from uuid import UUID

from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

OFFERING_FIELDS = ("kind", "offering_key", "match_criteria_json", "planning_json", "structure_json",
                   "review_gate_default")


def _refuse_offering_fields(values: Any) -> Any:
    """Offering profile fields are written only through /offerings, which validates them."""
    if not isinstance(values, dict):
        return values
    for name in OFFERING_FIELDS:
        if name not in values:
            continue
        if name == "kind" and values[name] == "campaign":
            continue
        raise ValueError(f"{name} is an offering field: create and change offerings through /offerings")
    return values


def _refuse_retired_variant(values: Any) -> Any:
    """A retired variant can no longer be set; stored rows that carry one still read and edit elsewhere."""
    if not isinstance(values, dict):
        return values
    from app.services.variants import registry  # the registry imports app.models

    if registry.is_retired(values.get("variant")):
        raise ValueError(registry.RETIRED_VARIANT_WRITE_REFUSAL.format(key=values["variant"].strip()))
    return values


class CampaignCreate(BaseModel):
    _no_offering_fields = model_validator(mode="before")(_refuse_offering_fields)
    _no_retired_variant = model_validator(mode="before")(_refuse_retired_variant)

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


class CampaignUpdate(BaseModel):
    _no_offering_fields = model_validator(mode="before")(_refuse_offering_fields)
    _no_retired_variant = model_validator(mode="before")(_refuse_retired_variant)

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


class CampaignRead(CampaignCreate):
    model_config = ConfigDict(from_attributes=True)

    kind: str = "campaign"
    offering_key: str | None = None
    match_criteria_json: str = "{}"
    planning_json: str = "{}"
    structure_json: str = "{}"
    review_gate_default: bool = False
    id: UUID
    created_at: datetime
    updated_at: datetime
