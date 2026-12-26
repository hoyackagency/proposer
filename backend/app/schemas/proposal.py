from datetime import date, datetime
from uuid import UUID
from typing import Any, Literal
from app.schemas.gov import BidContext
from app.schemas.offers import Acceptance, AcceptanceWrite
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_intake import IntakeRead
from app.services.planning_documents.catalog import BiddingMethodology, DocumentKind, DocumentProfile


from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ExperienceSelection(BaseModel):
    pinned: list[str] = []
    excluded: list[str] = []


OMIT = "Omit to use the organization's default."
PROPOSAL_STATUSES = {"draft", "sent", "pending", "accepted", "declined"}
SCOPE_MAX_CHARS = 100_000


class ProposalCreate(BaseModel):
    client_id: UUID
    title: str
    project_name: str | None = None
    input_mode: str = "interactive"
    notes: str | None = None
    scope: str | None = Field(default=None, max_length=SCOPE_MAX_CHARS, description=(
        "The scope of work: the client's need, the deliverables and the constraints. Stored as the proposal's "
        "'Scope of work' source, which the writer reads; blank means none."))
    proposal_template: Literal["default", "gov"] | None = Field(default=None, description=OMIT)
    bid_context: BidContext = Field(default_factory=BidContext)
    gov_attach_msa: bool = False
    document_profile: DocumentProfile | None = Field(default=None, description=OMIT)
    planning_document_kinds: list[DocumentKind] = Field(default_factory=list)
    bidding_methodology: BiddingMethodology | None = Field(default=None, description=OMIT)
    max_block_hours: int | None = Field(default=None, gt=0)
    msa_template: str | None = Field(default=None, description=OMIT)
    campaign_ids_json: str = "[]"
    pricing_method: str | None = Field(default=None, description=OMIT)
    billing_rate_override: float | None = Field(default=None, ge=0)  # 0: this proposal does not show prices
    upwork_safe: bool | None = Field(default=None, description=OMIT)
    include_charts: bool | None = Field(default=None, description=OMIT)
    include_glance: bool | None = Field(default=None, description=OMIT)
    include_visuals: bool | None = Field(default=None, description=OMIT)
    hide_scope_limitations: bool | None = Field(default=None, description=OMIT)
    source_backed: bool | None = Field(default=None, description=OMIT)
    support_annual_percent: float | None = Field(default=None, ge=0, le=100)
    offering_key: str | None = None
    review_gate: bool | None = None
    contract_ids: list[UUID] | None = Field(default=None, description=(
        "The library contracts this proposal includes, in order (ids from GET /contracts). Omit to use the offering's "
        "default contracts, else the workspace's 'include on new proposals' contracts."))


class ValidityChoice(BaseModel):
    """How long the proposal is valid: the workspace default, a last day a person chose, or no expiration."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["default", "date", "off"]
    until: date | None = None

    @model_validator(mode="after")
    def _a_day_only_for_a_chosen_date(self) -> "ValidityChoice":
        if (self.mode == "date") != (self.until is not None):
            raise ValueError("Choose a date" if self.mode == "date" else "A date goes only with a date you choose")
        return self


class ProposalUpdate(BaseModel):
    validity: ValidityChoice | None = None
    acceptance: AcceptanceWrite | None = Field(default=None, description=(
        "Goes with status accepted: the day the client accepted, and after an offer has ended, which price holds."))
    title: str | None = None
    project_name: str | None = None
    status: str | None = None
    version: str | None = None
    input_mode: str | None = None
    notes: str | None = None
    proposal_template: Literal["default", "gov"] | None = None
    bid_context: BidContext | None = None
    gov_attach_msa: bool | None = None
    document_profile: DocumentProfile | None = None
    planning_document_kinds: list[DocumentKind] | None = None
    bidding_methodology: BiddingMethodology | None = None
    max_block_hours: int | None = Field(default=None, gt=0)
    msa_template: str | None = None
    campaign_ids_json: str | None = None
    pricing_method: str | None = None
    billing_rate_override: float | None = Field(default=None, ge=0)  # 0: this proposal does not show prices
    upwork_safe: bool | None = None
    include_charts: bool | None = None
    include_glance: bool | None = None
    include_visuals: bool | None = None
    hide_scope_limitations: bool | None = None
    msa_fields: dict[str, Any] | None = None
    support_annual_percent: float | None = Field(default=None, ge=0, le=100)
    payment_terms: PaymentTerms | None = None
    experience: ExperienceSelection | None = None
    offering_key: str | None = None
    review_gate: bool | None = None
    contract_ids: list[UUID] | None = Field(default=None, description=(
        "Replace the proposal's contracts with these library contracts, in order; [] includes none."))

    @field_validator("msa_fields")
    @classmethod
    def validate_msa_fields(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        # Placeholder overrides are plain text or numbers; the two control keys are typed strictly.
        if value is None:
            return None
        for key, item in value.items():
            if key == "commitment_package":
                if not isinstance(item, bool):
                    raise ValueError("msa_fields.commitment_package must be true or false")
            elif item is not None and (isinstance(item, bool) or not isinstance(item, (str, int, float))):
                raise ValueError(f"msa_fields.{key} must be text or a number")
        return value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        if normalized not in PROPOSAL_STATUSES:
            raise ValueError(f"status must be one of: {', '.join(sorted(PROPOSAL_STATUSES))}")
        return normalized


class ProposalRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    client_id: UUID
    title: str
    project_name: str | None
    status: str
    version: str
    input_mode: str
    notes: str | None
    proposal_template: Literal["default", "gov"] = "default"
    bid_context: BidContext = Field(default_factory=BidContext)
    gov_attach_msa: bool = False
    document_profile: DocumentProfile = "general"
    planning_document_kinds: list[DocumentKind] = Field(default_factory=list)
    bidding_methodology: BiddingMethodology = "sfp"
    max_block_hours: int | None = None
    msa_template: str
    campaign_ids_json: str
    pricing_method: str
    billing_rate_override: float | None
    upwork_safe: bool
    include_charts: bool = True
    include_glance: bool = True
    include_visuals: bool = True
    hide_scope_limitations: bool
    msa_fields: dict[str, Any] = Field(default_factory=dict)
    support_annual_percent: float | None = None
    payment_terms: PaymentTerms | None = None
    experience: ExperienceSelection = Field(default_factory=lambda: ExperienceSelection())
    engine_offer: dict | None = None
    source_backed: bool = False
    offering_id: UUID | None = None
    offering_key: str | None = None
    review_gate: bool | None = None
    effective_review_gate: bool = False
    # Stamped at the first persisted export when the organization sets a validity period, or the day a person chose.
    valid_until: date | None = None
    validity_mode: str = "default"  # default | date | off
    planned_valid_until: date | None = None  # what the files state if it is exported today; None: no expiration
    expired: bool = False
    acceptance: Acceptance | None = None  # how the client accepted; None while they have not, or it was never recorded
    created_at: datetime
    updated_at: datetime


class ProposalDetail(ProposalRead):
    qa_records: list[dict]
    cross_examination: dict | None = None
    pain_chain_analysis: dict | None = None
    pricing: list[dict]
    documents: list[dict]
    campaigns: list[dict] = []


class DraftUse(BaseModel):
    """One thing the written draft holds, in the words the page shows."""

    value: str | None = Field(default=None, description=(
        "What the next file made from the draft says. None when it cannot be read from the draft: say 'As written in "
        "the draft'."))
    new_drafts_use: str | None = Field(default=None, description=(
        "What a new draft would use today, only where that differs from the draft; else None."))


class DraftUses(BaseModel):
    """The signer, prices and payment terms the proposal's draft was written with. No cost, and no price it hides."""

    signed_by: DraftUse = Field(default_factory=DraftUse)
    prices: DraftUse = Field(default_factory=DraftUse)
    payment: DraftUse = Field(default_factory=DraftUse)


class ProposalPageRead(BaseModel):
    """What the page of one proposal reads: the whole record, of which only the fields below have a fixed form."""

    model_config = ConfigDict(extra="allow")

    draft_uses: DraftUses | None = Field(default=None, description=(
        "What the proposal's draft holds. None without a draft: the page then says what a draft would use."))
    intake: IntakeRead | None = Field(default=None, description=(
        "What was given for the proposal and what was read from it. None for one that was made with the form."))


class ProposalContractsWrite(BaseModel):
    """The contracts a proposal includes, in order (phase 13, FB-33). Ids come from the contract library (GET
    /contracts); an empty list includes none. `refresh` names contracts already on the list whose frozen text is dropped,
    so the next export prints their newest version."""

    contract_ids: list[UUID]
    refresh: list[UUID] = Field(default_factory=list)


class ProposalContractItem(BaseModel):
    contract_id: UUID
    title: str
    kind: str
    kind_label: str
    filename: str
    position: int
    version: int                       # the library's current version
    snapshot_version: int | None       # the version a saved export froze; None: nothing frozen yet
    outdated: bool                     # a newer library version exists than the frozen one
    archived: bool
    missing: list[str]                 # placeholders with no value
    placeholders: list[str]            # client fields printed as generic words


class ProposalContractsRead(BaseModel):
    items: list[ProposalContractItem]
    # A proposal with no list that still names a single MSA file (the legacy path); None otherwise.
    legacy_msa_template: str | None = None
