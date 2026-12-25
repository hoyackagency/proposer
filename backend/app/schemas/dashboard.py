"""What Home's wheel reads: every open proposal with its price, what it waits on and the day its wait counts from."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

OpenStatus = Literal["draft", "sent", "pending"]
# A draft waits on one of the first five; a proposal with the client waits on its status.
WaitsOn = Literal["ready", "needs_answer", "needs_price", "needs_draft", "being_written", "sent", "pending"]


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


class OpenProposals(BaseModel):
    proposals: list[OpenProposal]
