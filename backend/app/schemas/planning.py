"""Schemas for fixed-price planning engagements.

Counts in, hours and a fee out. Nothing here carries a price a model chose.
This module must not import app.schemas.proposal_writer (that module imports
PlanningScopeInputs from here).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PLANNING_KINDS: tuple[str, ...] = ("greenfield", "brownfield", "audit")
PLANNING_TIERS: tuple[str, ...] = ("poc", "sprint", "program")

PlanningKind = Literal["greenfield", "brownfield", "audit"]
PlanningTier = Literal["poc", "sprint", "program"]


class PlanningScopeInputs(BaseModel):
    """What the writer (or a human) says the plan must cover. Counts, not prices."""

    model_config = ConfigDict(extra="ignore")

    engagement_kind: PlanningKind
    tier: PlanningTier | None = Field(default=None, description="None lets the calculator decide.")
    functional_areas: int = Field(ge=1, description="Distinct feature areas in the FRD.")
    has_ux: bool = True
    ux_views: int = Field(default=0, ge=0, description="Screens or views to mock up.")
    prototype: bool = Field(default=False, description="Non-functional clickable prototype wanted.")
    external_integrations: int = Field(default=0, ge=0, description="External APIs or frameworks to cross-connect.")
    research_items: int = Field(default=0, ge=0, description="Algorithms or unknown logic to research.")
    compliance_or_nfr: bool = Field(default=False, description="A non-functional requirements document is needed.")
    repos_or_locations: int = Field(default=0, ge=0, description="Existing repos or code locations (brownfield / audit).")
    approx_loc_k: int = Field(default=0, ge=0, description="Thousands of lines of existing code.")
    client_hard_specs: bool = Field(default=False, description="The client supplies specs to plan against.")
    rationale: str = Field(default="", description="One paragraph: why these counts, with assumptions listed.")

    @field_validator("tier", mode="before")
    @classmethod
    def blank_tier_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("rationale", mode="before")
    @classmethod
    def rationale_to_text(cls, value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, list):
            return " ".join(str(item) for item in value)
        return str(value)


class PlanningLineItem(BaseModel):
    key: str
    label: str
    group: str
    quantity: float = Field(description="Driving count; 1 for fixed items; 0 when not included.")
    unit: str = Field(description="'fixed', or what each unit_hours is charged per.")
    fixed_hours: float = Field(description="AI-adjusted fixed hours at the recorded efficiency factor.")
    unit_hours: float = Field(description="AI-adjusted hours per unit at the recorded efficiency factor.")
    hours: float = Field(description="fixed_hours + unit_hours * quantity; 0 when not included.")
    included: bool
    basis: str = Field(default="", description="How the hours were derived, in words.")


class PlanningPricingTable(BaseModel):
    engagement_kind: str
    tier: str
    tier_source: Literal["requested", "calculator"]
    billing_rate: float
    scope: PlanningScopeInputs
    line_items: list[PlanningLineItem]
    subtotal_hours: float
    review_iteration_pct: float
    review_iteration_hours: float
    raw_hours: float
    billed_hours: float
    fixed_fee: float
    sprints: float
    timeline_weeks: int
    billing_mode: Literal["catalog_tier", "actual_hours"] = Field(
        default="catalog_tier",
        description="catalog_tier rounds billed hours to the tier minimum; actual_hours bills ceil(raw hours) with no tier minimum.",
    )
    efficiency_factor: float
    rounding_note: str
    review_scope: str = Field(default="", description="Client-facing text for the review-and-iteration row; the same string in the document and the UI.")
    catalog_version: str
    implementation_pricing_note: str
    audit_flags: list[str] = []


class PlanningQuoteRequest(BaseModel):
    scope: PlanningScopeInputs
    billing_rate: float = Field(gt=0)


class PlanningProposalPricingRequest(BaseModel):
    scope: PlanningScopeInputs
    billing_rate: float | None = Field(default=None, gt=0)


class PlanningCatalogItemRead(BaseModel):
    key: str
    label: str
    group: str
    fixed_hours: float
    unit_hours: float
    unit: str
    kinds: list[str]
    applies_when: str


class PlanningCatalogRead(BaseModel):
    catalog_version: str
    efficiency_factor: float
    calibration_efficiency_factor: float
    review_iteration_pct: float
    groups: list[dict[str, str]]
    items: list[PlanningCatalogItemRead]
    tiers: list[str]
    floors: dict[str, int]
    rounding: dict[str, str]
    tier_selection: dict[str, str]
    ceiling_hours: int
    historical_fee_band: list[float]
    implementation_pricing_note: str
    audit_pricing_note: str
