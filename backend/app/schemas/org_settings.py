"""The organization settings document: the company profile regrouped, one model per group (Unified Settings step 3)."""

from datetime import datetime
from decimal import Decimal
from functools import cache
from typing import Annotated, Any, ClassVar, Literal
from zoneinfo import available_timezones
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.offer_templates.contracts import ExactDecimal
from app.offer_templates.contracts import CATEGORY_PATTERN
from app.schemas.estimation_method import EstimationMethod
from app.schemas.company_profile import (
    CompanyProfile, ExperienceEntry, clean_facts, known_checks, non_negative_rates, strip_policies, unique_ids,
)
from app.schemas.invoice_days import InvoiceDays
from app.schemas.payment_terms import PaymentTerms
from app.schemas.planning_document import PlanningTemplateDocument
from app.schemas.quote import QuoteTerms
from app.schemas.shows import Graph, Note
from app.services.planning_documents.catalog import BiddingMethodology, DocumentProfile
from app.services.visuals import prompts

_STRICT = ConfigDict(extra="forbid")


@cache
def zone_names() -> frozenset[str]:
    """The time zones there are. Read once: available_timezones walks the zone files, and every read of the settings
    checks its zone."""
    return frozenset(available_timezones())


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


def _no_yes_or_no(value):
    """false would be read as a rate of 0, which hides prices, and true as a rate of 1."""
    if isinstance(value, bool):
        raise ValueError("Enter an hourly rate.")
    return value


class CommercialSettings(BaseModel):
    """The commercial defaults. No field has a Python default: the values live in app.services.org_settings_seed."""

    model_config = _STRICT

    # None: no rate yet. 0: proposals do not show prices.
    default_billing_rate: Annotated[float | None, BeforeValidator(_no_yes_or_no)] = Field(ge=0, le=10000)
    default_support_annual_percent: float | None = Field(ge=0, le=100)
    payment_terms: MethodPaymentTerms
    weekly_pace_hours: float = Field(gt=0, le=80)
    max_pace_hours: float = Field(gt=0, le=80)
    short_bid_budget_max: float = Field(ge=0)
    quote_defaults: QuoteTerms
    validity_days: int | None = Field(ge=1, le=365)
    # Added later (settings_store.LATER): left out of the stored document while at their default.
    validity_off: bool = False  # no expiration date by default; the days above are kept for when it is on again
    time_zone: str | None = None  # an IANA name; decides which day is today. None: the day of whoever asks (person_zone)
    invoice_days: InvoiceDays | None = None  # when the monthly invoices of a new proposal go out. None: on the 1st of each month

    @model_validator(mode="after")
    def _pace_within_maximum(self) -> "CommercialSettings":
        if self.time_zone is not None and self.time_zone not in zone_names():
            raise ValueError("Choose a time zone from the list")
        if self.weekly_pace_hours > self.max_pace_hours:
            raise ValueError("weekly_pace_hours must not be above max_pace_hours")
        return self


_MARGIN = Annotated[ExactDecimal, Field(ge=0, lt=1)]  # a fraction: zero up to, not including, one; the column holds six places


def _six_places(value: Decimal) -> Decimal:
    if value.as_tuple().exponent < -6:
        raise ValueError("a margin has at most 6 decimal places")
    return value


class OrgMarginDefaults(BaseModel):
    """The margins a quote falls back to when a margin price sets none: one for every category, and per category."""

    model_config = _STRICT

    default: _MARGIN | None = None
    by_category: dict[Annotated[str, StringConstraints(pattern=CATEGORY_PATTERN)], _MARGIN] = Field(default_factory=dict, max_length=200)

    @field_validator("default")
    @classmethod
    def _default_places(cls, value: Decimal | None) -> Decimal | None:
        return None if value is None else _six_places(value)

    @field_validator("by_category")
    @classmethod
    def _category_places(cls, value: dict[str, Decimal]) -> dict[str, Decimal]:
        for margin in value.values():
            _six_places(margin)
        return value


class InternalPricingSettings(BaseModel):
    """Internal pricing: never rendered in client text and hidden from readers who are not owners."""

    model_config = _STRICT

    upwork_fee_percent: float = Field(default=10.0, ge=0, lt=50)
    rate_floor: float = Field(default=175.0, ge=0)
    labor_cost_rates: dict[Literal["project_management", "senior", "engineer_qa", "devops"], float] | None = None
    margin_defaults: OrgMarginDefaults | None = None  # offer templates: the margin a margin price falls back to (Plan 2b)

    non_negative_rates = field_validator("labor_cost_rates")(non_negative_rates)


class PhoneLine(BaseModel):
    model_config = _STRICT

    number: str = Field(min_length=1, max_length=40)
    label: str = Field(max_length=20)


class SignatureBlock(BaseModel):
    """The signature the writers close with: name, title, e-mail, phones and a scheduling link."""

    model_config = _STRICT

    name: str = Field(min_length=1, max_length=120)
    title: str = Field(max_length=120)
    email: str | None = Field(max_length=254)
    phones: list[PhoneLine] = Field(max_length=4)
    scheduling_url: str | None = Field(max_length=500, pattern=r"^https?://\S+$")


def contrast_with_white(hex_colour: str) -> float:
    """The WCAG 2 contrast ratio of a #RRGGBB colour with white (1 to 21)."""
    def linear(channel: int) -> float:
        value = channel / 255
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(int(hex_colour[i:i + 2], 16)) for i in (1, 3, 5))
    luminance = 0.2126 * red + 0.7152 * green + 0.0722 * blue
    return 1.05 / (luminance + 0.05)


# White text and white-page marks need this contrast: the primary and accent carry text, the highlight marks only.
MIN_CONTRAST_WITH_WHITE: dict[str, float] = {"primary": 4.5, "accent": 4.5, "highlight": 2.5}
_HEX = Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")]


class BrandColors(BaseModel):
    model_config = _STRICT

    primary: _HEX
    accent: _HEX
    highlight: _HEX

    @model_validator(mode="after")
    def _contrast(self) -> "BrandColors":
        for role, minimum in MIN_CONTRAST_WITH_WHITE.items():
            value = getattr(self, role)
            ratio = contrast_with_white(value)
            if ratio < minimum:
                raise ValueError(f"The {role} colour must have a contrast of at least {minimum}:1 with white; "
                                 f"{value} has {ratio:.1f}:1.")
        return self


class IdentitySettings(BaseModel):
    """Who the documents are from. No field has a Python default: the values live in app.services.org_settings_seed.
    Blank values are allowed (a client or partner organization's neutral identity); exports leave them out."""

    model_config = _STRICT

    prepared_by: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    legal_name: str = Field(max_length=160)
    address_lines: list[Annotated[str, StringConstraints(min_length=1, max_length=160)]] = Field(max_length=6)
    website: str | None = Field(max_length=200)
    footer: str = Field(max_length=160)
    # Server-owned: set by the logo upload; a save keeps them unless it sends None (app.services.settings_store).
    logo_light: str | None
    logo_dark: str | None
    colors: BrandColors
    signature: SignatureBlock | None
    # Server-owned: every signature and address the organization used before, so exports can recognise old drafts.
    signature_history: list[SignatureBlock]
    address_history: list[list[str]]


class MsaFieldSettings(BaseModel):
    """The organization's MSA placeholder values; a blank text is a gap msa_values_and_gaps reports."""

    model_config = _STRICT

    # The MSA placeholder names these fields fill, in field order (project_manager is hoyack_project_manager).
    PLACEHOLDER_KEYS: ClassVar[tuple[str, ...]] = (
        "governing_law_state", "forum_location", "initial_term_months", "renewal_term_months", "termination_notice_days",
        "transition_assistance_days", "strategic_extension_months", "material_transition_percent",
        "hoyack_project_manager",
    )

    governing_law_state: str = Field(max_length=80)
    forum_location: str = Field(max_length=120)
    initial_term_months: int = Field(ge=1, le=120)
    renewal_term_months: int = Field(ge=0, le=120)
    termination_notice_days: int = Field(ge=1, le=365)
    transition_assistance_days: int = Field(ge=0, le=365)
    strategic_extension_months: int = Field(ge=0, le=60)
    material_transition_percent: int = Field(ge=0, le=100)
    project_manager: str = Field(max_length=120)

    def as_placeholders(self) -> dict[str, str | int]:
        values = self.model_dump()
        values["hoyack_project_manager"] = values.pop("project_manager")
        return {name: values[name] for name in self.PLACEHOLDER_KEYS}


class ContractSettings(BaseModel):
    model_config = _STRICT

    # An MSA template file name, or "none" (no MSA, as on a proposal). Whether the file exists is checked at PATCH.
    default_msa_template: str = Field(min_length=1, max_length=200)
    msa_field_defaults: MsaFieldSettings


class DocumentDefaults(BaseModel):
    """What a new proposal starts with when the creating request leaves the field out."""

    model_config = _STRICT

    proposal_template: Literal["default", "gov"]
    document_profile: DocumentProfile
    bidding_methodology: BiddingMethodology
    pricing_method: Literal["auto", "t_and_m", "fixed_price", "value_pricing", "subscription", "license"]
    upwork_safe: bool
    include_charts: bool
    include_glance: bool
    include_visuals: bool
    hide_scope_limitations: bool
    source_backed: bool
    # Added later (settings_store.LATER). The graphs a new proposal starts with; None: nobody chose, as before the list
    # existed. No proposal reads it yet (17-15 step 3).
    graphs: list[Graph] | None = None
    notes: list[Note] | None = None  # the method notes a new proposal starts with; None: all of them


class WorkspacePlanningTemplate(BaseModel):
    """User-defined planning choices. Retired kinds in saved templates must remain readable."""

    model_config = _STRICT

    key: str = Field(pattern=r"^ws_[a-z0-9_]{1,60}$")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] = ""
    based_on: DocumentProfile | None = None
    methodology: BiddingMethodology
    max_block_hours: int | None = Field(default=None, gt=0)
    documents: list[PlanningTemplateDocument] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def validate_selection(self):
        kinds = {item.kind for item in self.documents}
        if len(kinds) != len(self.documents):
            raise ValueError("Choose each document only once.")
        if ("jira_register" in kinds or self.methodology == "story_points") and "jira_plan" not in kinds:
            raise ValueError("Story points and the Jira register require a Jira plan.")
        return self


class PlanningTemplatesSettings(BaseModel):
    model_config = _STRICT

    templates: list[WorkspacePlanningTemplate] = Field(default_factory=list, max_length=30)

    @field_validator("templates")
    @classmethod
    def unique_keys(cls, value):
        if len({item.key for item in value}) != len(value):
            raise ValueError("Choose a different key for each planning template.")
        return value


TYPED_PRICES = "typed"  # EstimationSettings.default: the person types the prices, and the app estimates none


class EstimationSettings(BaseModel):
    """How the workspace estimates (17-14 section 11.1): its own methods, and the one it uses unless a proposal says otherwise."""

    model_config = _STRICT

    methods: list[EstimationMethod] = Field(default_factory=list)
    default: str | None = None  # the key of a method, or TYPED_PRICES; None: not chosen


class EstimationChoice(BaseModel):
    """What a caller sees and saves: `default` "typed" is "I type the prices", a method's key is that method, None is not
    chosen. `methods` left out keeps the ones there are, as an older app sends only the choice."""

    model_config = _STRICT

    default: str | None = None
    methods: list[EstimationMethod] | None = Field(default=None, max_length=30)

    @model_validator(mode="after")
    def _known(self) -> "EstimationChoice":
        if self.methods is not None:
            if len({method.key for method in self.methods}) != len(self.methods):
                raise ValueError("Give each method its own key.")
            if self.default not in (None, TYPED_PRICES) and self.default not in {m.key for m in self.methods if not m.archived}:
                raise ValueError("Choose a method you have, or choose to type the prices.")
        return self


class WriterSettings(BaseModel):
    model_config = _STRICT

    policies: list[str] = []
    facts: list[str] = []  # OD-5: statements the writer may use in every proposal; they never override (company_profile)
    past_performance: list[ExperienceEntry] = []
    check_severities: dict[str, Literal["block", "warn", "off"]] = {}

    known_checks = field_validator("check_severities")(known_checks)
    strip_policies = field_validator("policies")(strip_policies)
    clean_facts = field_validator("facts")(clean_facts)
    unique_ids = model_validator(mode="after")(unique_ids)


class VisualsSettings(BaseModel):
    """Workspace cover preferences. A standalone or legacy document has neutral defaults.
    The store resolves workspace defaults and resets. Composition and exclusions stay fixed."""

    model_config = _STRICT

    style_prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)] = (
        prompts.DEFAULT_STYLE_PROMPT)
    scene_direction: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)] = (
        prompts.DEFAULT_SCENE_DIRECTION)


class OrgSettings(BaseModel):
    model_config = _STRICT

    commercial: CommercialSettings
    internal_pricing: InternalPricingSettings = Field(default_factory=InternalPricingSettings)
    identity: IdentitySettings
    writer: WriterSettings = Field(default_factory=WriterSettings)
    contract: ContractSettings
    document_defaults: DocumentDefaults
    visuals: VisualsSettings = Field(default_factory=VisualsSettings)
    planning_templates: PlanningTemplatesSettings = Field(default_factory=PlanningTemplatesSettings)
    estimation: EstimationSettings = Field(default_factory=EstimationSettings)


class OrgSettingsRead(OrgSettings):
    """What a reader sees: internal pricing is left out unless the caller may see it, and of the ways to estimate only
    the choice this version knows."""

    internal_pricing: InternalPricingSettings | None = None
    estimation: EstimationChoice = Field(default_factory=EstimationChoice)

    @field_validator("estimation", mode="before")
    @classmethod
    def _choice_only(cls, value: Any) -> Any:
        value = value if isinstance(value, dict) else value.model_dump()
        methods, default = value.get("methods") or [], value.get("default")
        keys = {method["key"] if isinstance(method, dict) else method.key for method in methods}
        return {"default": default if default == TYPED_PRICES or default in keys else None, "methods": methods}


# The groups a caller may save.
GROUPS: dict[str, type[BaseModel]] = {
    "commercial": CommercialSettings,
    "internal_pricing": InternalPricingSettings,
    "identity": IdentitySettings,
    "writer": WriterSettings,
    "contract": ContractSettings,
    "document_defaults": DocumentDefaults,
    "visuals": VisualsSettings,
    "planning_templates": PlanningTemplatesSettings,
    "estimation": EstimationSettings,
}

# What a caller sends for a group, where that is not the whole group.
SENT_GROUPS: dict[str, type[BaseModel]] = {**GROUPS, "estimation": EstimationChoice}

# The groups a company profile holds only part of (identity: prepared_by) or none of; from_profile takes the rest
# from its `base`.
BASE_GROUPS: tuple[str, ...] = ("identity", "contract", "document_defaults", "visuals", "planning_templates")

# Settings a company profile never held: they live only in the settings document, and a profile write keeps them.
NON_PROFILE_FIELDS: frozenset[str] = frozenset({"margin_defaults"})

# The profile fields that are internal pricing; a profile read for a non-owner drops them.
INTERNAL_PROFILE_FIELDS: frozenset[str] = frozenset(InternalPricingSettings.model_fields) - NON_PROFILE_FIELDS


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


def from_profile(profile: CompanyProfile, commercial: CommercialSettings, *,
                 base: "OrgSettings | None" = None) -> OrgSettings:
    """The settings a company profile stands for. The profile holds only part of the commercial group: its support
    percent and its default payment terms (the hourly terms) are laid over `commercial`, which gives the rest. Of the
    identity it holds only prepared_by, and none of the contract and document defaults: `base` gives those (None: the
    seed)."""
    data = profile.model_dump()
    if base is None:
        from app.services.org_settings_seed import seed_contract, seed_document_defaults, seed_identity
        rest = {"identity": seed_identity(), "contract": seed_contract(), "document_defaults": seed_document_defaults(),
                "visuals": VisualsSettings(), "planning_templates": PlanningTemplatesSettings()}
    else:
        rest = {group: getattr(base, group) for group in BASE_GROUPS}
    groups: dict[str, Any] = {} if base is None else {"estimation": base.estimation.model_dump()}
    for group in GROUPS:
        if group != "commercial":
            kept = rest.get(group) or (getattr(base, group) if base is not None else None)  # fields the profile does not hold
            start = kept.model_dump() if kept is not None else {}
            groups[group] = {**start, **{name: data[name] for name in _profile_fields(group)}}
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
            values = getattr(settings, group).model_dump()
            merged.update({name: values[name] for name in _profile_fields(group)})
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
