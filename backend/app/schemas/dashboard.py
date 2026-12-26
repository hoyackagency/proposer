"""What Home's wheel reads: every open proposal with its price, what it waits on and the day its wait counts from."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

OpenStatus = Literal["draft", "sent", "pending"]
# A draft waits on one of the first five; a proposal with the client waits on its status.
WaitsOn = Literal["ready", "needs_answer", "needs_price", "needs_draft", "being_written", "sent", "pending"]


class OpenFacts(BaseModel):
    """What the rule for a draft's next step asks, as the proposal's own page reads it, so a list and the page name the same
    step. Nothing here changes `waits_on`."""

    checking: bool = Field(default=False, description="With being_written: a review reads the draft, or its answers are applied.")
    has_brief: bool | None = Field(default=None, description="With needs_draft: something is selected in the brief.")
    open_questions: int = Field(default=0, description=(
        "With needs_draft: the needed questions about the work that have no answer."))
    draft_ids: list[UUID] = Field(default=[], description=(
        "The newest draft, and the drafts whose prices it still has. Empty where a person is not asked to look at prices."))
    price: Literal["ok", "unset", "missing", "term"] = Field(default="ok", description=(
        "unset: nobody said how the prices are set. missing: the price is 0 and was not left out on purpose. "
        "term: a price recurs, and nobody said for how long."))
    items_to_check: int = Field(default=0, description="Quote items whose quantity nobody has confirmed.")
    cover: Literal["ok", "missing", "failed", "choose", "making"] = Field(default="ok", description=(
        "ok: there is a cover, it was left out on purpose, or this workspace cannot make one."))
    review_questions: int = Field(default=0, description="Questions of the review without an answer.")
    answers_to_apply: int = Field(default=0, description="Answers to the review that can be put into the draft now.")
    file: Literal["none", "old", "repriced", "recovered", "ready"] = Field(default="none", description=(
        "The newest file: old, the draft was written after it; repriced, the prices or the terms changed since; "
        "recovered, another cover was picked since."))


class OpenProposal(BaseModel):
    id: UUID
    client: str
    title: str
    project_name: str | None
    status: OpenStatus
    waits_on: WaitsOn = Field(description=(
        "The first that fits for a draft: being_written (a write, a review or an answer pass is queued or running), "
        "needs_draft (no finished draft, or the last write failed), needs_price (the price is 0 and was not left out on "
        "purpose), needs_answer (the finished review left a question that is not answered and applied), ready. A sent "
        "or pending proposal waits on its status."))
    question: str | None = Field(default=None, description=(
        "With needs_answer: the first question the review left for the owner that still waits."))
    write_failed: bool = Field(default=False, description="With needs_draft: the last write failed.")
    price: float = Field(description=(
        "The contract value the proposal's quote shows, with an offer the client still has. 0: no price."))
    prices_hidden: bool = Field(default=False, description=(
        "The draft leaves its prices out on purpose (a rate of 0). It never needs a price."))
    updated_at: datetime = Field(description="The last change, counting quote, price, draft and review work.")
    sent_at: datetime | None = Field(default=None, description=(
        "The last time it was marked Sent. None for a draft, and for one marked Sent before sent days were saved."))
    waiting_since: datetime = Field(description=(
        "The day the wait counts from: the last change of a draft; sent_at of a sent or pending proposal, or its last "
        "change where no sent day is saved."))
    from_link: bool = Field(description="A submitted brief of a discovery link started it, not a person here.")
    facts: OpenFacts | None = Field(default=None, description="Of a draft. None for a sent one, and where they cannot be read.")


class OpenProposals(BaseModel):
    proposals: list[OpenProposal]
