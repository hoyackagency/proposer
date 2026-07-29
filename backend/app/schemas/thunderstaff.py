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


class ThunderstaffTermRow(BaseModel):
    """One row of the 12/24/36-month comparison table."""

    term_months: int
    discount_rate: float
    recurring_monthly: float
    amortized_monthly: float
    monthly_shown: float
    setup_fee: float
    contract_total: float


class ThunderstaffPricingModel(BaseModel):
    connector_count: int
    complexity: str
    term_months: int
    platform_fee: float
    tier_price: float
    base_monthly: float
    discount_rate: float
    recurring_monthly: float
    build_cost: float
    amortized_monthly: float
    monthly_shown: float
    setup_fee: float
    contract_total: float
    connectors: list[ThunderstaffConnector] = Field(default_factory=list)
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
    """

    overview_objectives: str
    issues_you_face: str
    solutions_that_define_success: str
    scope_limitations: list[str]
    pricing: str
    executive_summary: str
    subscription_pricing: ThunderstaffPricingModel | None = None
    roi: ThunderstaffRoi | None = None
