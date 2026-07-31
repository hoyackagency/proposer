"""Schemas for the Thunderstaff subscription variant.

Deliberately separate from ProposalDraft/PricingCostModel. Those are
hours-shaped -- billing rate, weekly burn, timeline weeks, milestone hours --
and a subscription deal has none of that. Keeping them apart also means the
Hoyack draft serialization is unchanged, which the golden test depends on.
"""

from pydantic import BaseModel, Field


class ThunderstaffConnector(BaseModel):
    """One selected connector.

    ``complexity`` here is advisory only: it is shown in review to justify a
    deal-level override, and is never fed to the pricing engine, which takes a
    single deal-level complexity exactly as computeRecurringPricing does.
    """

    label: str
    category: str
    complexity: str


class ThunderstaffLineItem(BaseModel):
    """One explicitly priced monthly line.

    Used when a deal is quoted as named lines rather than a uniform tier rate --
    e.g. a large enrichment engine that carries its own negotiated price
    alongside ordinary tier-priced connectors.
    """

    label: str
    amount: float
    complexity: str | None = None


class ThunderstaffTermRow(BaseModel):
    """One row of the 12/24/36-month comparison table."""

    term_months: int
    discount_rate: float
    recurring_monthly: float
    amortized_monthly: float
    monthly_credit: float = 0.0
    monthly_shown: float
    setup_fee: float
    contract_total: float


class ThunderstaffPricingModel(BaseModel):
    connector_count: int
    complexity: str
    #: Connector counts per tier when priced from a mix, e.g.
    #: {"high": 6, "medium": 6, "low": 3}. Empty for single-complexity deals.
    complexity_mix: dict[str, int] = Field(default_factory=dict)
    term_months: int
    platform_fee: float
    #: Per-connector tier price, or the blended average when priced from a mix.
    tier_price: float
    base_monthly: float
    discount_rate: float
    recurring_monthly: float
    build_cost: float
    amortized_monthly: float
    #: Founding-partner discount applied to the monthly fee, shown as a line item.
    #: A discount the client cannot see reads as an arbitrary price.
    monthly_credit: float = 0.0
    monthly_shown: float
    #: List build price before any credit. Zero when the deal has no build fee.
    build_list_cost: float = 0.0
    #: Credit against the build, e.g. a founding-partner or referral credit.
    build_credit: float = 0.0
    #: Net amount due at execution: build_list_cost - build_credit.
    setup_fee: float
    contract_total: float
    connectors: list[ThunderstaffConnector] = Field(default_factory=list)
    #: Explicit per-line pricing. When present the renderer shows these instead
    #: of tier-aggregated rows.
    line_items: list[ThunderstaffLineItem] = Field(default_factory=list)
    term_comparison: list[ThunderstaffTermRow] = Field(default_factory=list)


class ThunderstaffRoi(BaseModel):
    basis: str
    burdened_hourly: float
    employees: int
    wasted_hrs_per_day: float
    recaptured_hrs_month: float
    monthly_savings: float
    monthly_cost: float
    net_monthly: float
    annual_savings: float
    payback_months: float | None = None


class ThunderstaffDraft(BaseModel):
    """Client-facing draft for a subscription proposal.

    Same six narrative sections as the Hoyack draft, but the pricing section is
    rendered from ``subscription_pricing`` rather than written by the model.

    ``adversarial_estimate_notes`` and ``research_plan`` carry no meaning for a
    subscription deal, but they are part of the contract every draft reader
    expects: document_service and the section editor both load a stored run via
    ProposalDraft.model_validate_json, which returns None on any validation
    failure. Omitting these fields renders an empty document with no error
    surfaced anywhere. They stay, defaulted and unused.
    """

    overview_objectives: str
    issues_you_face: str
    solutions_that_define_success: str
    scope_limitations: list[str]
    pricing: str
    executive_summary: str
    adversarial_estimate_notes: list[str] = Field(default_factory=list)
    research_plan: list[str] = Field(default_factory=list)
    subscription_pricing: ThunderstaffPricingModel | None = None
    roi: ThunderstaffRoi | None = None
