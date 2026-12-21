"""Versioned Gov inputs and drafts, independent of the legacy draft contract."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BidRequirement(StrictModel):
    id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    source: str = "Bid details"
    evaluation_factor: str = ""
    evidence: str = ""


class PastPerformance(StrictModel):
    project: str
    performer_role: str
    dates: str = ""
    scope: str = ""
    result: str = ""
    relevance: str = ""
    reference: str = ""


class PriceItemLabel(StrictModel):
    item_id: str
    description: str = ""
    period: str = ""
    assumptions: str = ""
    # Explicit fixed-price amount for this row. When every item carries one, the Gov price
    # table shows these amounts exactly and the estimator is not called.
    amount: float | None = Field(default=None, gt=0)
    # Informational hour-equivalents shown beside an explicit amount; never used to recompute it.
    hours: float | None = Field(default=None, gt=0)


class BidContext(StrictModel):
    buyer_type: Literal["unspecified", "private", "public", "prime_contractor"] = "unspecified"
    buyer_name: str = ""
    reference: str = ""
    due_date: str = ""
    period_of_performance: str = ""
    place_of_performance: str = ""
    validity_period: str = ""
    instructions: str = ""
    evaluation_factors: str = ""
    required_volumes: str = ""
    formatting: str = ""
    required_forms: str = ""
    amendments: str = ""
    offeror: str = ""
    capabilities: str = ""
    staffing: str = ""
    payment_terms: str = ""
    price_schedule: str = ""
    # Explicit schedule for the price section's duration line (replaces ceil(hours / weekly hours)).
    price_duration_weeks: float | None = Field(default=None, gt=0)
    price_finish: str = ""
    assumptions: str = ""
    attachments: str = ""
    authorized_legend: str = ""
    requirements: list[BidRequirement] = Field(default_factory=list)
    past_performance: list[PastPerformance] = Field(default_factory=list)
    price_items: list[PriceItemLabel] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_requirements(self):
        ids = [r.id for r in self.requirements]
        if len(ids) != len(set(ids)):
            raise ValueError("Requirement IDs must be unique")
        return self


class GovTable(StrictModel):
    columns: list[str]
    rows: list[dict[str, str]] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent_rows(self):
        if not self.columns or len(self.columns) != len(set(self.columns)):
            raise ValueError("Table columns must be nonempty and unique")
        if any(set(row) != set(self.columns) for row in self.rows):
            raise ValueError("Every table row must match its columns")
        return self


class GovSection(StrictModel):
    id: str
    title: str = ""
    content: str = ""
    table: GovTable | None = None
    applicable: bool = True
    omission_reason: str = ""
    sources: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def explained_omission(self):
        if not self.applicable and not self.omission_reason.strip():
            raise ValueError("An omitted section needs a reason")
        return self


class ReviewItem(StrictModel):
    id: str
    kind: str
    severity: Literal["warning", "required"] = "required"
    section_id: str
    requirement_id: str = ""
    explanation: str
    resolved: bool = False
    resolution: str = ""


class OutlineDeliverable(StrictModel):
    id: str
    name: str
    requirement_ids: list[str] = Field(default_factory=list)
    milestone: str = ""


class OutlineWorkPackage(StrictModel):
    name: str
    summary: str
    requirement_ids: list[str] = Field(default_factory=list)


class OutlineRole(StrictModel):
    role: str
    responsibility: str


class OutlineMilestone(StrictModel):
    id: str
    name: str
    timing: str = ""


class GovOutline(StrictModel):
    deliverables: list[OutlineDeliverable]
    work_packages: list[OutlineWorkPackage]
    roles: list[OutlineRole] = Field(default_factory=list)
    milestones: list[OutlineMilestone] = Field(default_factory=list)
    key_assumptions: list[str] = Field(default_factory=list)


class GovNarrative(StrictModel):
    sections: list[GovSection]
    assumptions: list[str] = Field(default_factory=list)
    review_items: list[ReviewItem] = Field(default_factory=list)
    # The plan the outline call fixed for the section calls. Stored with the draft but left out of the schema the model is asked to return; drafts written before it have none.
    # A draft without one is dumped without the key (not "outline": null), so a draft saved or edited without an outline stays readable by an image whose GovNarrative forbids the key (the rollback image before Phase A).
    outline: SkipJsonSchema[GovOutline | None] = Field(default=None, exclude_if=lambda value: value is None)


class GovContractAttachment(StrictModel):
    title: str
    kind: str
    text: str
    placeholders: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class GovProposalDraft(GovNarrative):
    template_key: Literal["gov"] = "gov"
    template_version: Literal[1] = 1
    bid_context: BidContext = Field(default_factory=BidContext)
    pricing_snapshot: dict = Field(default_factory=dict)
    engine_charts: SkipJsonSchema[dict | None] = Field(default=None, exclude=True)
    pricing_source: str = ""
    commercial_variant: str
    engagement_kind: str
    cover: dict[str, str]
    attach_msa: bool = False
    msa_template: str = "none"
    msa_text: str = ""
    contract_attachments: list[GovContractAttachment] = Field(default_factory=list)
    # Client keys the attached MSA printed as generic words when msa_text was frozen; drafts that predate it default to [].
    msa_placeholders: list[str] = Field(default_factory=list)
    milestone_scope: dict[str, str] = Field(default_factory=dict)


class GovDraftUpdate(StrictModel):
    template_key: Literal["gov"]
    sections: list[GovSection] | None = None
    review_items: list[ReviewItem] | None = None
    milestone_scope: dict[str, str] | None = None
