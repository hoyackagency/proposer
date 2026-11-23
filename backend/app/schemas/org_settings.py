"""The organization settings document: the company profile regrouped, one model per group (Unified Settings step 3)."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.schemas.company_profile import (
    CompanyProfile, ExperienceEntry, known_checks, non_negative_rates, strip_policies, unique_ids,
)
from app.schemas.payment_terms import PaymentTerms
from app.schemas.quote import QuoteTerms

_STRICT = ConfigDict(extra="forbid")


class HourlyTerms(BaseModel):
    """Time-and-materials work: the advance and the days an invoice is due (none: no due date)."""

    model_config = _STRICT

    advance_percent: float = Field(ge=0, le=100)
    net_days: int | None = Field(ge=1, le=180)


class FixedPriceTerms(BaseModel):
    model_config = _STRICT

    deposit_percent: float = Field(ge=0, le=100)
    net_days: int = Field(ge=1, le=180)


class SubscriptionTerms(BaseModel):
    model_config = _STRICT

    net_days: int = Field(ge=1, le=180)


class MethodPaymentTerms(BaseModel):
    """The organization's default payment terms, one set per pricing method."""

    model_config = _STRICT

    hourly: HourlyTerms
    fixed_price: FixedPriceTerms
    subscription: SubscriptionTerms


class CommercialSettings(BaseModel):
    """The commercial defaults. No field has a Python default: the values live in app.services.org_settings_seed."""

    model_config = _STRICT

    default_billing_rate: float | None = Field(gt=0, le=10000)
    default_support_annual_percent: float | None = Field(ge=0, le=100)
    payment_terms: MethodPaymentTerms
    weekly_pace_hours: float = Field(gt=0, le=80)
    max_pace_hours: float = Field(gt=0, le=80)
    short_bid_budget_max: float = Field(ge=0)
    quote_defaults: QuoteTerms
    validity_days: int | None = Field(ge=1, le=365)

    @model_validator(mode="after")
    def _pace_within_maximum(self) -> "CommercialSettings":
        if self.weekly_pace_hours > self.max_pace_hours:
            raise ValueError("weekly_pace_hours must not be above max_pace_hours")
        return self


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

    commercial: CommercialSettings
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


# The profile fields of the commercial group; the profile's default_payment_terms is the group's hourly terms.
PROFILE_COMMERCIAL_FIELDS: tuple[str, ...] = ("default_support_annual_percent", "default_payment_terms")


def _profile_fields(group: str) -> list[str]:
    return [name for name in GROUPS[group].model_fields if name in CompanyProfile.model_fields]


# PUT /company-profile answers a default_payment_terms of another type with this, as a 422.
PROFILE_TERMS_NOT_HOURLY = ("default_payment_terms must be deposit_monthly. "
                            "Set payment terms by pricing method in Settings.")


def hourly_from_profile(terms: PaymentTerms | None) -> HourlyTerms:
    """The hourly terms a profile's default_payment_terms stands for: none is the seed; deposit_monthly keeps its
    advance and due days. Any other type has no place in the settings: ValueError."""
    if terms is None:
        from app.services.org_settings_seed import SEED_HOURLY_TERMS
        return SEED_HOURLY_TERMS.model_copy()
    if terms.type != "deposit_monthly":
        raise ValueError(PROFILE_TERMS_NOT_HOURLY)
    return HourlyTerms(advance_percent=terms.advance_percent, net_days=terms.net_days)


def profile_payment_terms(hourly: HourlyTerms) -> PaymentTerms | None:
    """The profile's default_payment_terms for the hourly terms: none at the seed (as the profile read before), else
    deposit_monthly with their advance and due days."""
    from app.services.org_settings_seed import SEED_HOURLY_TERMS
    if hourly == SEED_HOURLY_TERMS:
        return None
    return PaymentTerms(type="deposit_monthly", advance_percent=hourly.advance_percent, net_days=hourly.net_days)


def recorded_payment_terms(terms: PaymentTerms | None) -> PaymentTerms:
    """The terms a profile's or a defaults snapshot's default_payment_terms stands for: none is the hourly terms at the
    seed (profile_payment_terms records those as none), anything else is itself."""
    if terms is not None:
        return terms
    from app.services.org_settings_seed import SEED_HOURLY_TERMS
    return PaymentTerms(type="deposit_monthly", advance_percent=SEED_HOURLY_TERMS.advance_percent,
                        net_days=SEED_HOURLY_TERMS.net_days)


def from_profile(profile: CompanyProfile, commercial: CommercialSettings) -> OrgSettings:
    """The settings a company profile stands for. The profile holds only part of the commercial group: its support
    percent and its default payment terms (the hourly terms) are laid over `commercial`, which gives the rest."""
    data = profile.model_dump()
    groups: dict[str, Any] = {group: {name: data[name] for name in _profile_fields(group)}
                              for group in GROUPS if group != "commercial"}
    payment_terms = commercial.payment_terms.model_copy(
        update={"hourly": hourly_from_profile(profile.default_payment_terms)})
    groups["commercial"] = commercial.model_copy(update={
        "default_support_annual_percent": profile.default_support_annual_percent, "payment_terms": payment_terms,
    }).model_dump()
    return OrgSettings.model_validate(groups)


def to_profile(settings: OrgSettings) -> CompanyProfile:
    merged: dict[str, Any] = {}
    for group in GROUPS:
        if group != "commercial":
            merged.update(getattr(settings, group).model_dump())
    merged["default_support_annual_percent"] = settings.commercial.default_support_annual_percent
    merged["default_payment_terms"] = profile_payment_terms(settings.commercial.payment_terms.hourly)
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
