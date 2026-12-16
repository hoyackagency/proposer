"""What the usage routes answer and the 402 a generation past a limit gets (NRST-122): the shapes the front end's
generated client reads. The values come from app.services.generation_usage."""

from pydantic import BaseModel, Field


class MeterRead(BaseModel):
    """One limit: what is used, what generations in progress hold, the limit (null when nothing limits) and whether
    ``used + in_progress`` has reached it."""

    used: int
    in_progress: int
    limit: int | None
    reached: bool


class ProposalGenerationsRead(MeterRead):
    """The plan's limit on every full write: ``proposal_generations_per_month`` in the Stripe billing period (Sales Rep),
    or ``proposal_generations_per_day`` in any rolling 24 hours (Founder). ``window`` says which."""

    resets_at: str = Field(description="When the next place frees by time, UTC (ISO 8601, ending in Z): the end of the "
                                       "billing period or of the month, or, for the rolling 24 hours, the oldest "
                                       "counted generation plus 24 hours (a day from now when none is counted).")
    plan: str | None
    plan_name: str | None
    window: str = Field(description="billing_period (the subscription's Stripe period), rolling_24h or calendar_month "
                                    "(a plan with no billing period).")


class UsageRead(BaseModel):
    """The caller's organization in its plan's window (GET /usage)."""

    plan: str | None = Field(description="The plan in force; null with sign-in off.")
    plan_name: str | None
    plan_required: bool = Field(description="True when the plan allows no proposals (the plan `none` or one whose "
                                            "proposals_per_month is 0): every generation is refused until a plan is "
                                            "chosen.")
    payment_required: bool = Field(description="True when the plan is `none` because the subscription's payment failed "
                                               "(past_due or unpaid): generation is paused until it is paid, and "
                                               "existing proposals stay readable, editable and exportable.")
    resets_at: str = Field(description="The same instant as proposal_generations.resets_at.")
    proposals: MeterRead = Field(description="New proposals this month. A proposal is started by its first counted "
                                             "generation of either kind, a full write or a section regeneration, and "
                                             "counts in that month.")
    revisions_per_proposal: int | None = Field(description="What the plan allows each proposal after the generation "
                                                           "that started it; null when nothing limits it.")
    proposal_generations: ProposalGenerationsRead


class ProposalUsageRead(BaseModel):
    """One proposal (GET /proposals/{id}/usage)."""

    revisions: MeterRead = Field(description="Its generations after the one that started it, a full write and a "
                                             "section regeneration one each; in_progress once it has started.")
    written: bool = Field(description="True when the proposal has started (it has a counted generation of either "
                                      "kind), so its next generation is a revision; false when that generation starts "
                                      "a new proposal of the month.")


class GenerationLimitDetail(BaseModel):
    """The detail of a 402: the generation would go past a limit of the organization's plan."""

    code: str = Field(description="payment_required when the subscription's payment failed (update it in Settings, "
                                  "Billing), plan_required when the plan allows no proposals (choose a plan there), "
                                  "else generation_limit_reached.")
    message: str
    limit_kind: str = Field(description="proposals_per_month, revisions_per_proposal, "
                                        "proposal_generations_per_month or proposal_generations_per_day.")
    used: int
    in_progress: int
    limit: int | None
    resets_at: str
    plan: str | None
    plan_name: str | None


class GenerationLimitResponse(BaseModel):
    """The body of a 402 from a write or a section regeneration."""

    detail: GenerationLimitDetail
