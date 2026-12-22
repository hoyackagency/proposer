"""Portable setup document and the common result of a proposed fill. No workspace secrets."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, create_model

from app.schemas import org_settings as org
from app.schemas.company_profile import ExperienceEntry
from app.schemas.contract import ContractCreate
from app.schemas.offering import OfferingMatchCriteria
from app.schemas.quote import QuoteTerms

SETUP_FORMAT = "northstar-setup"
SETUP_VERSION = 1


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


def _partial(name: str, model: type[BaseModel], fields: str, **children):
    """Use an explicit allowlist even when the storage model gains fields. Retain constraints on
    individual values, then run cross-field validators on the proposed settings over the current ones."""
    definitions = {}
    for key in fields.split():
        source = model.model_fields[key]
        annotation = children.get(key, source.rebuild_annotation())
        definitions[key] = (annotation | None, None)
    return create_model(name, __base__=Draft, **definitions)


PhoneDraft = _partial("PhoneDraft", org.PhoneLine, "number label")
ColorsDraft = _partial("ColorsDraft", org.BrandColors, "primary accent highlight")
IdentityDraft = _partial("IdentityDraft", org.IdentitySettings, "prepared_by legal_name address_lines website footer colors",
                         colors=ColorsDraft)
DetailsDraft = _partial("DetailsDraft", org.MsaFieldSettings,
                        "governing_law_state forum_location initial_term_months renewal_term_months termination_notice_days "
                        "transition_assistance_days strategic_extension_months material_transition_percent project_manager")
DefaultsDraft = _partial("DefaultsDraft", org.DocumentDefaults,
                         "proposal_template document_profile bidding_methodology pricing_method include_charts "
                         "include_glance include_visuals")
TermsDraft = _partial("TermsDraft", org.MethodPaymentTerms, "hourly fixed_price subscription",
                      hourly=_partial("HourlyDraft", org.HourlyTerms, "advance_percent net_days"),
                      fixed_price=_partial("FixedPriceDraft", org.FixedPriceTerms, "deposit_percent net_days"),
                      subscription=_partial("SubscriptionDraft", org.SubscriptionTerms, "net_days"))
QuoteDraft = _partial("QuoteDraft", QuoteTerms, "term_months renewal deposit_basis deposit_period")
CommercialDraft = _partial("CommercialDraft", org.CommercialSettings,
                           "default_billing_rate default_support_annual_percent payment_terms weekly_pace_hours "
                           "max_pace_hours short_bid_budget_max quote_defaults validity_days",
                           payment_terms=TermsDraft, quote_defaults=QuoteDraft)
ExperienceDraft = _partial("ExperienceDraft", ExperienceEntry,
                           "title client_type client_name may_name_client summary outcomes tags offerings")
ContractDraft = _partial("ContractDraft", ContractCreate, "kind title body_markdown include_by_default")
MatchDraft = _partial("MatchDraft", OfferingMatchCriteria, "description include_signals exclude_signals example_titles")


class PersonDraft(Draft):
    full_name: str | None = None
    title: str | None = None
    email: str | None = None
    phones: list[PhoneDraft] | None = None
    scheduling_url: str | None = None


class PricingRow(Draft):
    milestone: str | None = None
    scope: str | None = None
    hours: float | None = None
    estimate: float | None = None
    notes: str | None = None


PricingMethod = DefaultsDraft.model_fields["pricing_method"].rebuild_annotation()
BillingRate = CommercialDraft.model_fields["default_billing_rate"].rebuild_annotation()


class OfferingDraft(Draft):
    name: str | None = None
    description: str | None = None
    target_client_profile: str | None = None
    deliverables: list[str] | None = None
    exclusions: list[str] | None = None
    win_themes: list[str] | None = None
    pricing_table: list[PricingRow] | None = None
    default_pricing_method: PricingMethod = None
    default_billing_rate: BillingRate = None
    match_criteria: MatchDraft | None = None


class Account(Draft):
    person: PersonDraft | None = None


class Business(Draft):
    identity: IdentityDraft | None = None


class Services(Draft):
    commercial: CommercialDraft | None = None
    offerings: list[OfferingDraft] | None = None


class Experience(Draft):
    past_performance: list[ExperienceDraft] | None = None


class Facts(Draft):
    rules: list[str] | None = None
    facts: list[str] | None = None


class Contracts(Draft):
    details: DetailsDraft | None = None
    library: list[ContractDraft] | None = None


class Proposal(Draft):
    defaults: DefaultsDraft | None = None
    visual_style: str | None = None
    brief: str | None = Field(default=None, max_length=4000)


class SetupDocument(Draft):
    format: Literal["northstar-setup"]
    version: Literal[1]
    account: Account | None = None
    business: Business | None = None
    services: Services | None = None
    experience: Experience | None = None
    facts: Facts | None = None
    contracts: Contracts | None = None
    proposal: Proposal | None = None


class MissingField(Draft):
    """One detail a list item still needs before it can be saved, worded for the person who adds it."""
    field: str
    label: str
    help: str
    example: str | None = None
    max_length: int | None = None


class SetupFieldRead(Draft):
    path: str
    label: str
    current: JsonValue = None
    proposed: JsonValue = None
    original: JsonValue = None
    preview: JsonValue = None
    status: Literal["empty", "same", "differs", "new_item", "duplicate", "invalid"]
    confidence: Literal["provided", "high", "medium", "low"]
    evidence: str | None = None
    note: str | None = None
    default_accept: bool = False
    invalid_reason: str | None = None
    # An invalid row that lists details here was read and can be saved once an edit supplies them.
    # Not `missing`: /setup/status already uses that name for display labels.
    missing_fields: list[MissingField] = Field(default_factory=list)


class SetupSectionRead(Draft):
    id: str
    step: str
    title: str
    state: Literal["pending", "running", "ready", "invalid", "failed", "skipped", "empty"]
    fields: list[SetupFieldRead] = Field(default_factory=list)


class SetupFillRead(Draft):
    id: UUID
    status: Literal["queued", "waiting", "running", "completed", "failed"]
    path: Literal["structured", "csv", "model", "website"]
    source_kind: Literal["paste", "file", "url"]
    source_name: str | None = None
    scope: list[str]
    created_at: datetime
    updated_at: datetime
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    sections: list[SetupSectionRead] = Field(default_factory=list)
    applied_at: datetime | None = None


class ApplyRequest(Draft):
    accept: list[str] = Field(max_length=1000)
    edits: dict[str, JsonValue] = Field(default_factory=dict, max_length=1000)


class AppliedField(Draft):
    path: str
    status: Literal["written", "same", "changed_since_review", "refused"]
    message: str


class AppliedGroup(Draft):
    group: str
    status: Literal["written", "unchanged", "refused"]
    fields: list[AppliedField]


class AppliedRow(Draft):
    path: str
    status: Literal["created", "updated", "skipped", "refused", "needs_rate"]
    message: str
    key: str | None = None


class ApplyResult(Draft):
    groups: list[AppliedGroup] = Field(default_factory=list)
    offerings: list[AppliedRow] = Field(default_factory=list)
    past_performance: list[AppliedRow] = Field(default_factory=list)
    contracts: list[AppliedRow] = Field(default_factory=list)
    onboarding_answers: dict[str, str] = Field(default_factory=dict)
    settings_version: int | None = None
