import json
import re
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (BaseModel, ConfigDict, Field, StringConstraints, field_serializer, field_validator, model_serializer,
                      model_validator)
from pydantic.json_schema import SkipJsonSchema

from app.schemas.payment_terms import PaymentTerms
from app.schemas.planning import PLANNING_KINDS, PlanningPricingTable, PlanningScopeInputs

PLANNING_ENGAGEMENT_KINDS = PLANNING_KINDS

# A Hermes gateway profile name: one segment of the route /p/<profile>/v1.
HERMES_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
DIRECT_PROVIDERS_DISABLED = (
    "Direct model providers are disabled; Proposer calls models through Hermes profiles. Set hermes_profile instead."
)
LLM_MODEL_NEEDS_HERMES = (
    'llm_model is only accepted together with llm_provider "hermes", as a Hermes profile name; use hermes_profile.'
)


def invalid_profile_message(profile: str) -> str:
    return f"Invalid Hermes profile name {profile!r}: use letters, digits, '-' or '_' (e.g. 'proposal-writer')."


class DateRange(BaseModel):
    start: date
    end: date
    label: Literal["Freeze", "Blackout"] = "Blackout"

    @model_validator(mode="after")
    def order_ends(self) -> "DateRange":
        if self.end < self.start:
            raise ValueError("end must not be before start")
        return self

    @field_serializer("start", "end")
    def serialize_date(self, value: date) -> str:
        return value.isoformat()


class EngagementTerm(BaseModel):
    initial_months: int | None = None
    then: Literal["month_to_month", "renew", "end"] = "month_to_month"


class ClientDates(BaseModel):
    start_date: date | None = None
    target_date: date | None = None
    target_milestone: str | None = None
    blackouts: list[DateRange] = []

    @field_serializer("start_date", "target_date")
    def serialize_date(self, value: date | None) -> str | None:
        return value.isoformat() if value is not None else None


class FasterOption(BaseModel):
    # No pace up to the organization's maximum pace (Settings, Proposals, Commercial) meets the date when weekly_hours is None.
    weekly_hours: int | None
    weeks: int | None
    end_date: date | None
    meets: date

    @field_serializer("end_date", "meets")
    def serialize_date(self, value: date | None) -> str | None:
        return value.isoformat() if value is not None else None


class PricingTaskEstimate(BaseModel):
    task: str
    hours: float
    notes: str | None = None


class PricingMilestoneEstimate(BaseModel):
    milestone: str
    scope: str
    tasks: list[PricingTaskEstimate] = []
    hours: float
    estimate: float
    notes: str | None = None
    # Set by code on every milestone, and only where a person gave a line a rate of its own: then no one rate is printed.
    rate: SkipJsonSchema[float | None] = None
    start_week: SkipJsonSchema[float | None] = None
    end_week: SkipJsonSchema[float | None] = None
    blackout_safe: SkipJsonSchema[bool] = False

    @model_serializer(mode="wrap")
    def _omit_unset_planned_weeks(self, handler):
        data = handler(self)
        for key in ("rate", "start_week", "end_week", "blackout_safe"):
            if data.get(key) is None or data.get(key) is False:
                data.pop(key, None)
        return data


class PricingCostModel(BaseModel):
    billing_rate: float = 125
    recommended_weekly_hours: float = 15
    weekly_burn: float = 1875
    timeline_weeks: int = 1
    total_hours: float = 0
    total_budget: float = 0
    milestones: list[PricingMilestoneEstimate] = []
    deferred_items: list[str] = []
    constraint_rationale: str = ""
    pricing_method: SkipJsonSchema[str | None] = None
    client_budget: SkipJsonSchema[float | None] = None
    client_monthly_budget: SkipJsonSchema[float | None] = None
    budget_gap_reason: SkipJsonSchema[str] = ""
    monthly_fee: SkipJsonSchema[float | None] = None
    term_months: SkipJsonSchema[int | None] = None
    payment_terms: SkipJsonSchema[PaymentTerms | None] = None
    start_date: SkipJsonSchema[date | None] = None
    start_date_assumed: SkipJsonSchema[bool] = False
    blackouts: SkipJsonSchema[list[DateRange]] = []
    faster_option: SkipJsonSchema[FasterOption | None] = None
    engagement_term: SkipJsonSchema[EngagementTerm | None] = None
    client_dates: SkipJsonSchema[ClientDates | None] = None
    # The owner chose not to show prices (a rate of 0). Set by code, never by the model. It does not mean free, and a
    # total of 0 alone does not mean hidden.
    prices_hidden: SkipJsonSchema[bool] = False
    # The person types the prices, as quote items (app.services.estimates.store). Set by code, always with prices_hidden:
    # the model then holds no hours, no milestones and no price, only the payment terms.
    prices_typed: SkipJsonSchema[bool] = False

    @field_serializer("start_date")
    def serialize_date(self, value: date | None) -> str | None:
        return value.isoformat() if value is not None else None

    @model_serializer(mode="wrap")
    def _omit_empty_rc3_fields(self, handler):
        data = handler(self)
        for key in ("pricing_method", "client_budget", "client_monthly_budget", "budget_gap_reason", "monthly_fee", "term_months",
                    "payment_terms", "start_date", "start_date_assumed", "blackouts", "faster_option",
                    "engagement_term", "client_dates", "prices_hidden", "prices_typed"):
            value = data.get(key)
            if value is None or value is False or value == "" or value == []:
                data.pop(key, None)
        return data

    @field_validator("constraint_rationale", mode="before")
    @classmethod
    def join_rationale_lists(cls, value: object) -> object:
        # Models sometimes return the rationale as a list of sentences.
        if value is None:
            return ""
        if isinstance(value, list):
            return " ".join(str(item).strip() for item in value if str(item).strip())
        return value


# Updraft 16.2 (CORP-03, D-WB7): the move grammar of the owner's past winning Upwork letters plus this job's
# move content, and a few scrubbed structure illustrations. The bounds equal Updraft's
# app/services/letter_structure.py FIELD_CAPS, so a request Updraft built is never refused (a 422 is a
# definite generate failure there). Every model ignores unknown keys, so a later Updraft key never 422s a draft.
LetterMoveId = Literal["can_do", "past_work", "how", "close"]


class LetterMoveSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: LetterMoveId
    instruction: Annotated[str, StringConstraints(max_length=400)]


class SourcedExperience(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: Annotated[str, StringConstraints(max_length=80)]
    # Updraft cuts basis to its detail cap (80), so the bound here is 80, not tighter.
    basis: Annotated[str, StringConstraints(max_length=80)] | None = None
    detail: Annotated[str, StringConstraints(max_length=80)] | None = None


class CapabilityFallback(BaseModel):
    model_config = ConfigDict(extra="ignore")

    claim: Annotated[str, StringConstraints(max_length=300)]
    source: Annotated[str, StringConstraints(max_length=200)] | None = None


class LengthBand(BaseModel):
    """Accepted, never rendered: Proposer's own 50-90-word short-summary rule stays."""

    model_config = ConfigDict(extra="ignore")

    min_words: int | None = None
    max_words: int | None = None


class LetterStructure(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: int
    can_do_mode: Literal["direct", "scoped"]
    moves: list[LetterMoveSpec] = Field(min_length=1, max_length=6)
    sourced_experience: list[SourcedExperience] = Field(default_factory=list, max_length=5)
    capability_fallback: CapabilityFallback | None = None
    length: LengthBand | None = None


class ProposalWriterRequest(BaseModel):
    target_budget: float | None = Field(default=None, description="Client's real budget constraint.")
    adversarial_constraints: str | None = Field(
        default=None,
        description="External constraints, objections, emails, budget signals, or delivery notes to apply adversarially.",
    )
    allow_research_plan: bool = True
    payment_terms: PaymentTerms | None = Field(default=None, description="Structured payment terms; when set they replace parsing of the constraint text.")
    include_exhibits: bool = Field(default=False, description="Add the Exhibits section: the milestone task breakdown plus writer-built tables from the input. No dollar amounts.")
    force_llm: bool = False
    hermes_profile: str | None = Field(
        default=None,
        description=(
            "Hermes gateway profile that writes this draft. Blank means the configured default: the proposal_writer "
            "agent config's hermes_profile, then HERMES_PROFILE. Hermes owns the model and the reasoning settings."
        ),
    )
    # Input-only aliases for existing callers: llm_provider must be "hermes" and llm_model is then the profile name.
    llm_provider: str | None = Field(default=None, description='Deprecated alias: only "hermes" is accepted; direct model providers are disabled.')
    llm_model: str | None = Field(default=None, description='Deprecated alias for hermes_profile; accepted only together with llm_provider "hermes".')
    research_mode: str | None = Field(default=None, description="Internal research depth mode such as off, plan, or deep.")
    pricing_method: str | None = Field(default=None, description="Pricing method such as auto, t_and_m, fixed_price, value_pricing, subscription, or license.")
    billing_rate_override: float | None = Field(default=None, ge=0, description="Optional blended billing rate override for this proposal generation; 0 writes it without showing prices.")
    engagement_kind: Literal["greenfield", "brownfield", "audit", "implementation"] | None = Field(
        default=None,
        description="greenfield, brownfield, or audit prices a fixed-price planning engagement from the planning catalog; implementation or None keeps the existing writer paths.",
    )
    planning_tier: Literal["poc", "sprint", "program"] | None = Field(default=None, description="Force the planning tier instead of letting the calculator decide.")
    planning_billing: Literal["catalog_tier", "actual_hours"] | None = Field(
        default=None,
        description=(
            "actual_hours bills a planning engagement at ceil(raw hours) with no tier minimum; catalog_tier or None "
            "keeps the catalog's tier rounding. Ignored outside a planning engagement."
        ),
    )
    planning_scope_override: PlanningScopeInputs | None = Field(default=None, description="Hand the planning counts in directly and skip the scope-sizing model.")
    target_monthly_budget: float | None = Field(default=None, description="Monthly cap or upper band, e.g. 25000 for $20-25k.")
    start_date: date | None = Field(default=None, description="Requested start date.")
    target_date: date | None = Field(default=None, description="Requested completion date.")
    target_milestone: str | None = Field(default=None, description="Milestone for the target date; None means everything.")
    blackouts: list[DateRange] = Field(default=[], description="Dates when delivery work is paused.")
    weekly_hours: float | None = Field(default=None, gt=0, description="An explicit pace from the owner.")
    engagement_term: EngagementTerm | None = Field(default=None, description="Initial engagement term and renewal behaviour.")
    short_bid: bool | None = Field(default=None, description="None = auto.")
    short_upwork_summary: bool | None = Field(
        default=None,
        description="Shorten only the Upwork executive summary; keep the full proposal unchanged.",
    )
    letter_structure: LetterStructure | None = Field(
        default=None,
        description=(
            "Updraft's winning-bid corpus (Phase 16.2): the ordered letter moves, the sourced past-work facts and the "
            "capability fallback. Shapes only the short Upwork executive summary; never a fact for pricing or scope."
        ),
    )
    style_exemplars: list[Annotated[str, StringConstraints(max_length=1500)]] | None = Field(
        default=None,
        max_length=3,
        description=(
            "Updraft's winning-bid corpus (Phase 16.2): up to three scrubbed past winning letters, shown to the writer "
            "as untrusted structure illustrations only, never as facts or instructions."
        ),
    )

    @field_serializer("start_date", "target_date")
    def serialize_date(self, value: date | None) -> str | None:
        return value.isoformat() if value is not None else None

    @field_validator("hermes_profile", "llm_provider", "llm_model", "research_mode", "pricing_method")
    @classmethod
    def normalize_blank_strings(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("engagement_kind", "planning_tier", "planning_billing", mode="before")
    @classmethod
    def blank_planning_strings_are_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def hermes_is_the_only_provider(self) -> "ProposalWriterRequest":
        provider = self.llm_provider.lower() if self.llm_provider else None
        if provider not in (None, "hermes"):
            raise ValueError(DIRECT_PROVIDERS_DISABLED)
        if provider is None and self.llm_model:
            raise ValueError(LLM_MODEL_NEEDS_HERMES)
        if provider == "hermes":
            self.llm_provider = "hermes"
            if self.llm_model and not self.hermes_profile:
                self.hermes_profile = self.llm_model
        if self.hermes_profile and not HERMES_PROFILE_RE.match(self.hermes_profile):
            raise ValueError(invalid_profile_message(self.hermes_profile))
        return self

    @model_validator(mode="after")
    def force_fixed_price_for_planning(self) -> "ProposalWriterRequest":
        if self.engagement_kind in PLANNING_ENGAGEMENT_KINDS:
            if self.pricing_method not in (None, "auto", "fixed_price"):
                raise ValueError(
                    f"pricing_method must be fixed_price for a {self.engagement_kind} planning engagement, not {self.pricing_method}"
                )
            self.pricing_method = "fixed_price"
        return self


class ProposalWriterInputRequest(ProposalWriterRequest):
    input_text: str | None = Field(default=None, description="Raw discovery notes, requirements, transcript, or proposal input.")
    definition_snapshot_id: UUID | None = Field(
        default=None, description="An immutable definition snapshot of this proposal to write from instead of input_text.")

    @model_validator(mode="after")
    def one_input(self) -> "ProposalWriterInputRequest":
        if (self.input_text is None) == (self.definition_snapshot_id is None):
            raise ValueError("Provide exactly one of input_text or definition_snapshot_id")
        return self


def _exhibit_text(value: object) -> str:
    return "" if value is None else str(value)


class Exhibit(BaseModel):
    """One supporting table in the Exhibits section. Fields are lenient so a writer's output always
    parses; app.services.exhibits.validate_exhibit enforces the content rules."""

    title: str = ""
    intro: str = ""
    columns: list[str] = []
    rows: list[list[str]] = []
    source: Literal["computed", "writer"] = "writer"
    # Where the table binds inside the MSA Statement of Work; None = computed -> schedule, otherwise additional.
    sow_section: Literal["scope", "schedule", "fees", "support", "additional"] | None = None

    @field_validator("title", "intro", mode="before")
    @classmethod
    def text_fields(cls, value: object) -> str:
        return _exhibit_text(value)

    @field_validator("columns", mode="before")
    @classmethod
    def column_labels(cls, value: object) -> list[str]:
        return [_exhibit_text(item) for item in value] if isinstance(value, list) else []

    @field_validator("rows", mode="before")
    @classmethod
    def row_cells(cls, value: object) -> list[list[str]]:
        if not isinstance(value, list):
            return []
        return [[_exhibit_text(cell) for cell in row] for row in value if isinstance(row, list)]

    @field_validator("sow_section", mode="before")
    @classmethod
    def known_section(cls, value: object) -> object:
        return value if value in ("scope", "schedule", "fees", "support", "additional") else None

    @field_validator("source", mode="before")
    @classmethod
    def known_source(cls, value: object) -> str:
        return value if value in ("computed", "writer") else "writer"


class RelevantExperience(BaseModel):
    """A past performance entry as rendered in this proposal (snapshot of the company library)."""

    id: str
    title: str
    text: str


class ProposalDraftUpdate(BaseModel):
    overview_objectives: str | None = None
    issues_you_face: str | None = None
    solutions_that_define_success: str | None = None
    scope_limitations: list[str] | None = None
    pricing: str | None = None
    executive_summary: str | None = None
    exhibits: list[Exhibit] | None = None
    relevant_experience: list[RelevantExperience] | None = None
    milestone_scope: dict[str, str] | None = None


class ProposalSectionRegenerateRequest(BaseModel):
    section_key: str = Field(description="Draft field to regenerate.")
    instruction: str | None = Field(default=None, description="Optional guidance for the regeneration.")


# A leading list marker on a line: "- ", "* ", "• ", "3. " or "3) ".
_BULLET = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+")


class ProposalDraft(BaseModel):
    overview_objectives: str
    issues_you_face: str
    solutions_that_define_success: str
    scope_limitations: list[str]
    pricing: str
    executive_summary: str
    adversarial_estimate_notes: list[str]
    research_plan: list[str] = []
    pricing_model: PricingCostModel | None = None
    exhibits: list[Exhibit] = []
    # Writer output: library ids it chose; finalize turns them into relevant_experience and clears them.
    relevant_experience_ids: list[str] = []
    relevant_experience: list[RelevantExperience] = []
    # WS3c: owner-edited milestone scope lines for the engine tables; hidden from the writer schema.
    milestone_scope: SkipJsonSchema[dict[str, str]] = {}
    # WS3c: the engine run whose offer priced this draft at write time; hidden from the writer schema.
    # A stamped draft with no usable offer blocks export (engine_stale) instead of shipping its own pricing.
    engine_run_id: SkipJsonSchema[str | None] = None
    # Render-time only (bind_standard); never stored. engine_charts also carries the WS12 schedule charts.
    engine_contract: SkipJsonSchema[dict[str, str] | None] = Field(default=None, exclude=True)
    engine_charts: SkipJsonSchema[dict | None] = Field(default=None, exclude=True)
    # WS12, render-time only (engagement_binding.bind): {"schedule": EngagementSchedule}; never stored.
    engagement: SkipJsonSchema[dict | None] = Field(default=None, exclude=True)
    short_bid: SkipJsonSchema[bool] = False
    short_upwork_summary: SkipJsonSchema[bool] = Field(
        default=False, exclude_if=lambda value: value is False
    )

    @field_validator("scope_limitations", "adversarial_estimate_notes", "research_plan", mode="before")
    @classmethod
    def listify_text(cls, value: object) -> object:
        # Smaller models answer a list field with one paragraph or a bulleted string (staging UAT 2026-12-08).
        if isinstance(value, str):
            return [line for line in (_BULLET.sub("", raw).strip() for raw in value.splitlines()) if line]
        if isinstance(value, list):
            return [item if isinstance(item, str) else str(item) for item in value]
        return value

    @field_validator("relevant_experience_ids", mode="before")
    @classmethod
    def string_ids(cls, value: object) -> list[str]:
        return [str(item) for item in value if isinstance(item, (str, int))] if isinstance(value, list) else []

    @field_validator("exhibits", mode="before")
    @classmethod
    def keep_exhibit_objects(cls, value: object) -> list:
        if not isinstance(value, list):
            return []
        # A non-object entry becomes a titled, column-less exhibit so validation drops it with a note.
        return [item if isinstance(item, (dict, Exhibit)) else {"title": item[:120] if isinstance(item, str) and item.strip() else "(not an object)"} for item in value]

    @model_serializer(mode="wrap")
    def _omit_empty_exhibits(self, handler):
        # Drafts without exhibits serialize exactly as before the Exhibits section existed.
        data = handler(self)
        if isinstance(data, dict):
            for key in ("exhibits", "relevant_experience_ids", "relevant_experience", "milestone_scope", "engine_run_id", "short_bid"):
                if not data.get(key):
                    data.pop(key, None)
        return data

    @field_validator("pricing", mode="before")
    @classmethod
    def stringify_pricing(cls, value: object) -> str:
        return stringify_text(value)

    @field_validator(
        "overview_objectives",
        "issues_you_face",
        "solutions_that_define_success",
        "executive_summary",
        mode="before",
    )
    @classmethod
    def stringify_paragraph_field(cls, value: object) -> str:
        return stringify_text(value)


def stringify_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n\n".join(str(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(f"{key}: {item}" for key, item in value.items())
    return json.dumps(value, indent=2)


class PlanningDraft(ProposalDraft):
    """A ProposalDraft plus the deterministic planning table behind its pricing.

    A subclass so ProposalDraft's JSON schema, pinned by the golden test, does
    not change. The shared draft reader validates output_json as ProposalDraft
    and ignores these extra keys.
    """

    planning_table: PlanningPricingTable | None = None
    planning_scope: PlanningScopeInputs | None = None
