"""The organization settings document: the company profile regrouped, one model per group (Unified Settings step 3)."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.schemas.company_profile import (
    CompanyProfile, ExperienceEntry, known_checks, non_negative_rates, strip_policies, unique_ids,
)
from app.schemas.payment_terms import PaymentTerms

_STRICT = ConfigDict(extra="forbid")


class CommercialSettings(BaseModel):
    model_config = _STRICT

    default_support_annual_percent: float | None = Field(default=15.0, ge=0, le=100)
    default_payment_terms: PaymentTerms | None = None


class InternalPricingSettings(BaseModel):
    """Internal pricing: never rendered in client text and hidden from readers who are not owners."""

    model_config = _STRICT

    upwork_fee_percent: float = Field(default=10.0, ge=0, lt=50)
    rate_floor: float = Field(default=175.0, ge=0)
    labor_cost_rates: dict[Literal["project_management", "senior", "engineer_qa", "devops"], float] | None = None

    non_negative_rates = field_validator("labor_cost_rates")(non_negative_rates)


class IdentitySettings(BaseModel):
    model_config = _STRICT

    prepared_by: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] = "Brandon Cross"


class WriterSettings(BaseModel):
    model_config = _STRICT

    policies: list[str] = []
    past_performance: list[ExperienceEntry] = []
    check_severities: dict[str, Literal["block", "warn", "off"]] = {}

    known_checks = field_validator("check_severities")(known_checks)
    strip_policies = field_validator("policies")(strip_policies)
    unique_ids = model_validator(mode="after")(unique_ids)


class OrgSettings(BaseModel):
    model_config = _STRICT

    commercial: CommercialSettings = Field(default_factory=CommercialSettings)
    internal_pricing: InternalPricingSettings = Field(default_factory=InternalPricingSettings)
    identity: IdentitySettings = Field(default_factory=IdentitySettings)
    writer: WriterSettings = Field(default_factory=WriterSettings)


class OrgSettingsRead(OrgSettings):
    """What a reader sees: internal pricing is left out unless the caller may see it."""

    internal_pricing: InternalPricingSettings | None = None


GROUPS: dict[str, type[BaseModel]] = {
    "commercial": CommercialSettings,
    "internal_pricing": InternalPricingSettings,
    "identity": IdentitySettings,
    "writer": WriterSettings,
}

# The profile fields that are internal pricing; a profile read for a non-owner drops them.
INTERNAL_PROFILE_FIELDS: frozenset[str] = frozenset(InternalPricingSettings.model_fields)


def from_profile(profile: CompanyProfile) -> OrgSettings:
    data = profile.model_dump()
    return OrgSettings.model_validate({
        group: {name: data[name] for name in model.model_fields} for group, model in GROUPS.items()
    })


def to_profile(settings: OrgSettings) -> CompanyProfile:
    merged: dict[str, Any] = {}
    for group in GROUPS:
        merged.update(getattr(settings, group).model_dump())
    return CompanyProfile.model_validate(merged)


class SettingsDocument(BaseModel):
    organization_id: UUID | None
    version: int
    updated_at: datetime
    updated_by: str
    settings: OrgSettingsRead


class SettingChange(BaseModel):
    field: str
    old: Any
    new: Any


class SettingsEventRead(BaseModel):
    version: int
    at: datetime
    actor_id: str
    actor_name: str
    group: str
    changes: list[SettingChange]
