"""Portable setup document and the common result of a proposed fill. No workspace secrets."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, create_model, model_validator

from app.schemas import org_settings as org
from app.schemas.company_profile import ExperienceEntry
from app.schemas.contract import ContractCreate
from app.schemas.offering import OfferingMatchCriteria
from app.schemas.quote import QuoteTerms, TablePrice

SETUP_FORMAT = "northstar-setup"
SETUP_VERSION = 1
# The kinds of work that setup offers (kinds.OFFERED), for a reader and for a person's own AI.
KINDS_OF_WORK = ("software_development, msp (managed IT services), mssp (managed security services, cybersecurity), it_integration "
                 "(IT consulting and systems integration), cloud_devops, ai_automation, data_engineering, erp_crm, consulting "
                 "(business consulting) or agency (creative or marketing). For any other kind, its name in a few words.")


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
                         "include_glance include_visuals",
                         # Free words, because a source names a kind of work in its own. kinds.py knows which one it is.
                         document_profile=Annotated[str, Field(max_length=80, description="The main kind of work: " + KINDS_OF_WORK)])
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


Confidence = Literal["provided", "high", "medium", "low"]
Origin = Literal["stated", "guess"]
# Why a value of a batch is not saved without a yes. The server decides it. The page only words it.
Hold = Literal["price", "commitment", "permission", "contract", "replaces", "conflict", "guess", "detail", "rate_needed",
               "rule", "unsure", "whose", "client_named", "same_name", "not_saved"]


class SourceRead(Draft):
    """One source of a batch. Ids count from 1 in the order added: files, then texts, then web addresses."""
    id: int
    kind: Literal["paste", "file", "url"]
    name: str  # the file name, "Pasted text 1", or the host of the address
    state: Literal["waiting", "read", "partly", "failed"]
    message: str | None = None  # why it failed or was cut, in plain words
    ours: bool = False  # known to be about this business
    from_ai: bool = False  # a pasted reply in our format
    # Whether it waits for the answer to "is this about your business?", with "source:<id>" as the path of the answer.
    # "later": that question was skipped. Until a yes, everything that only such sources say has the hold "whose".
    asks: Literal["now", "later"] | None = None
    says: list[str] = Field(default_factory=list)  # a few of its own words, for that question. Worked out when a review is sent.


class Option(Draft):
    """One side of a conflict between sources."""
    value: JsonValue
    source_ids: list[int]
    evidence: str | None = None
    words: str | None = Field(default=None, exclude_if=lambda value: value is None)  # for its button. Worked out when a review is sent.


class SetupDecision(Draft):
    state: Literal["saved", "skipped", "undone"]
    automatic: bool = False
    later: bool = False  # skipped with everything else at once, which is no answer to its own question
    at: datetime


class Finding(Draft):
    """What the steps of a batch pass to each other. Never sent to the page. Reading makes one per answer and source,
    combining joins them and fills options, similar and hold, and suggesting adds those with origin "guess"."""
    path: str  # "business.identity.legal_name" for a single value, "services.offerings" for one item of a list
    value: JsonValue
    source_ids: list[int]
    confidence: Confidence
    origin: Origin = "stated"
    evidence: str | None = None
    note: str | None = None
    basis: list[str] = Field(default_factory=list)
    options: list[Option] = Field(default_factory=list)
    # Positions, in the combined list, of the items that look alike. The review turns them into paths.
    similar: list[int] = Field(default_factory=list)
    hold: Hold | None = None
    said: list[dict] = Field(default_factory=list)  # what each source says of a service or project that several name


class SetupFieldRead(Draft):
    path: str
    label: str
    current: JsonValue = None
    proposed: JsonValue = None
    original: JsonValue = None
    preview: JsonValue = None
    status: Literal["empty", "same", "differs", "new_item", "duplicate", "invalid"]
    confidence: Confidence
    evidence: str | None = None
    note: str | None = None
    default_accept: bool = False
    invalid_reason: str | None = None
    # An invalid row that lists details here was read and can be saved once an edit supplies them.
    # Not `missing`: /setup/status already uses that name for display labels.
    missing_fields: list[MissingField] = Field(default_factory=list)
    # The rest is filled for a batch only.
    origin: Origin = "stated"
    source_ids: list[int] = Field(default_factory=list)
    basis: list[str] = Field(default_factory=list)  # the quotes a guess rests on
    options: list[Option] = Field(default_factory=list)  # filled when sources disagree
    similar: list[str] = Field(default_factory=list)  # paths of look-alike items, which are never merged
    hold: Hold | None = None
    decision: SetupDecision | None = None
    # A price, an offer, a promise, a client's name, a permission or the way the business works: never part of a yes to
    # everything. Worked out when a review is sent. Only what names a client is stored, for the review itself does not say
    # it. In a batch it is every value that is not saved and does not just wait for the rate.
    own_yes: bool = Field(default=False, exclude_if=lambda value: not value)
    # Whether two of the options have no source in common. One source can give several answers, and then no source
    # disagrees with another. Only there when there are options. Worked out when a review is sent.
    sources_disagree: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    # What was found and what is saved instead, in the words of the setup page. For a batch, when the two are different.
    words: str | None = Field(default=None, exclude_if=lambda value: value is None)
    saved_words: str | None = Field(default=None, exclude_if=lambda value: value is None)


class SetupSectionRead(Draft):
    id: str
    step: str
    title: str
    state: Literal["pending", "running", "ready", "invalid", "failed", "skipped", "empty"]
    fields: list[SetupFieldRead] = Field(default_factory=list)


class ServicePrices(Draft):
    """What one service of a list can have as quote items. `left_out`: its rows that stay a guide."""
    path: str  # of its price table
    service: str
    prices: list[TablePrice]
    left_out: list[str] = Field(default_factory=list)


class PriceList(Draft):
    """The prices of one source that wait for a yes. A yes is an apply with these paths and edits."""
    source_id: int
    prices: int  # how many it lists
    replaces: int = 0  # how many of its paths hold a saved price that is different
    paths: list[str]
    edits: dict[str, JsonValue] = Field(default_factory=dict)  # its own values, where another list says something else
    quotes: list[ServicePrices] = Field(default_factory=list)  # to ask "Put these prices on quotes?"


class PriceQuestion(Draft):
    """One question. With several lists, they give different prices for the same service, and the person chooses one."""
    lists: list[PriceList]
    paths: list[str]  # of all its lists. A no is a skip of these.


class NeededPart(Draft):
    """One of the four things that a proposal cannot do without, and that is not there yet."""
    id: Literal["account", "business", "services", "prices"]
    part: str  # its name on the setup page: "Who signs"
    missing: list[str]  # what of it: ["title"]
    words: str  # the same for a sentence: "the title of the person who signs"


class StillSet(Draft):
    """What the setup still holds after an undo of everything, and why it was not taken out."""
    path: str  # an undo of this path empties it, when `clear` says so
    label: str  # for a sentence: "payment terms", "1 fact"
    why: Literal["yours", "before"]  # the person typed it or said yes to it, or it was there and nobody can say who set it
    clear: bool


class SetupFillRead(Draft):
    id: UUID
    own_sources: list[int] | None = None  # the sources of this read, when it carries an earlier one on. None: all of them
    status: Literal["queued", "waiting", "running", "completed", "failed"]
    path: Literal["structured", "csv", "model", "website", "batch"]
    source_kind: Literal["paste", "file", "url"]
    source_name: str | None = None
    scope: list[str]
    created_at: datetime
    updated_at: datetime
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    sections: list[SetupSectionRead] = Field(default_factory=list)
    applied_at: datetime | None = None  # stays empty for a batch
    sources: list[SourceRead] = Field(default_factory=list)
    price_questions: list[PriceQuestion] = Field(default_factory=list)  # worked out when a batch is sent, never stored
    # How many values were saved by themselves and are not undone, by this read or an earlier one that it carries on.
    filled_in: int = 0  # "Undo all" takes these out.
    # What the setup still misses. An empty list: nothing. Only there for the newest batch and after its values were saved.
    needed: list[NeededPart] | None = Field(default=None, exclude_if=lambda value: value is None)
    # After an undo of everything: what is set all the same, as it is now. Not there at any other time.
    still_set: list[StillSet] | None = Field(default=None, exclude_if=lambda value: value is None)


class ApplyRequest(Draft):
    """`quotes`, for a batch: the answer to "Put these prices on quotes?" for each price table in `accept`, with the prices
    as the person saw them. An empty list is a no. A table that is not in it is saved without an answer, and the service
    asks later."""
    accept: list[str] = Field(max_length=1000)
    edits: dict[str, JsonValue] = Field(default_factory=dict, max_length=1000)
    quotes: dict[str, Annotated[list[TablePrice], Field(max_length=200)]] = Field(default_factory=dict, max_length=1000)
    own: bool = False  # a yes in the chat: beside it only what the same message brought is saved


class SkipRequest(Draft):
    """Either the named paths, or every open question and guess. Services that wait for a rate are never in "all".
    "source:2" is a no: that source is not about the business. With `later` it is no answer, only not asked again."""
    later: bool = False
    paths: list[str] = Field(default_factory=list, max_length=1000)
    all: bool = False

    @model_validator(mode="after")
    def one_choice(self):
        if self.all == bool(self.paths):
            raise ValueError("Choose what to skip, or skip all.")
        return self


class UndoRequest(Draft):
    """Either the named paths, or everything that this read filled in by itself."""
    paths: list[str] = Field(default_factory=list, max_length=1000)
    all: bool = False
    own: bool = False  # from the chat: only what this read brought, and nothing that it carries on

    @model_validator(mode="after")
    def one_choice(self):
        if self.all == bool(self.paths):
            raise ValueError("Choose what to undo, or undo all.")
        return self


class NotUndone(Draft):
    path: str
    message: str


class UndoResult(Draft):
    """The batch after the undo. A path in `refused` was changed since it was saved, and stays saved."""
    fill: SetupFillRead
    refused: list[NotUndone] = Field(default_factory=list)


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
