import json

from pydantic import BaseModel, Field, field_validator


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


class ProposalWriterRequest(BaseModel):
    target_budget: float | None = Field(default=None, description="Client's real budget constraint.")
    adversarial_constraints: str | None = Field(
        default=None,
        description="External constraints, objections, emails, budget signals, or delivery notes to apply adversarially.",
    )
    allow_research_plan: bool = True
    force_llm: bool = False
    llm_provider: str | None = Field(default=None, description="LLM provider to use for CrewAI generation.")
    llm_model: str | None = Field(default=None, description="Provider model name to use for CrewAI generation.")
    reasoning_effort: str | None = Field(default=None, description="Reasoning effort for providers/models that support it.")
    thinking_mode: str | None = Field(default=None, description="Provider thinking mode such as off, adaptive, or manual.")
    thinking_budget_tokens: int | None = Field(default=None, ge=1024, description="Manual Anthropic thinking token budget.")
    research_mode: str | None = Field(default=None, description="Internal research depth mode such as off, plan, or deep.")
    pricing_method: str | None = Field(default=None, description="Pricing method such as auto, t_and_m, fixed_price, value_pricing, subscription, or license.")
    billing_rate_override: float | None = Field(default=None, description="Optional blended billing rate override for this proposal generation.")

    @field_validator("llm_provider", "llm_model", "reasoning_effort", "thinking_mode", "research_mode", "pricing_method")
    @classmethod
    def normalize_blank_strings(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class ProposalWriterInputRequest(ProposalWriterRequest):
    input_text: str = Field(description="Raw discovery notes, requirements, transcript, or proposal input.")


class ProposalDraftUpdate(BaseModel):
    overview_objectives: str | None = None
    issues_you_face: str | None = None
    solutions_that_define_success: str | None = None
    scope_limitations: list[str] | None = None
    pricing: str | None = None
    executive_summary: str | None = None


class ProposalSectionRegenerateRequest(BaseModel):
    section_key: str = Field(description="Draft field to regenerate.")
    instruction: str | None = Field(default=None, description="Optional guidance for the regeneration.")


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
