import math
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, model_serializer, model_validator


class PaymentTerms(BaseModel):
    """Structured payment terms; when set on a proposal they replace parsing of free-text constraints."""

    type: Literal["upwork_escrow", "upwork_hourly", "deposit_monthly", "substantial_completion", "net", "monthly_fee"]
    advance_percent: float = Field(default=20, ge=0, le=100)
    review_days: int | None = Field(default=None, ge=1, le=90)
    net_days: int | None = Field(default=None, ge=1, le=180)
    monthly_amount: float | None = Field(default=None, gt=0)
    term_months: int | None = Field(default=None, ge=1, le=120)
    monthly_ceiling: float | None = Field(default=None, gt=0)
    weekly_hours_limit: int | None = Field(default=None, ge=1, le=80)  # upwork_hourly: the hourly contract's weekly limit

    @model_validator(mode="after")
    def require_monthly_fee_amount_and_term(self) -> "PaymentTerms":
        if self.type == "monthly_fee" and (self.monthly_amount is None or self.term_months is None):
            raise ValueError("monthly_fee terms need monthly_amount and term_months")
        return self

    @model_validator(mode="after")
    def hourly_has_no_advance_or_net_days(self) -> "PaymentTerms":
        """Upwork bills hourly work weekly from the contract: there is never an advance or an invoice due date."""
        if self.type == "upwork_hourly":
            self.advance_percent, self.net_days = 0, None
        return self

    @model_serializer(mode="wrap")
    def _omit_unset_monthly_fields(self, handler):
        data = handler(self)
        for key in ("monthly_amount", "term_months", "monthly_ceiling", "weekly_hours_limit"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


UPWORK_TYPES = ("upwork_escrow", "upwork_hourly")


def upwork_terms(terms: PaymentTerms | None, method: str | None, weekly_hours: float | None = None) -> PaymentTerms:
    """The Upwork terms of an Upwork-safe proposal. Upwork terms set explicitly are kept; any other terms become weekly
    hourly billing for time-and-materials work and milestone escrow for everything else (fixed price, value, engine and
    Gov milestones). An hourly contract without a weekly limit takes the pricing model's weekly pace, rounded up."""
    if terms is not None and terms.type in UPWORK_TYPES:
        result = terms
    elif method == "t_and_m":
        result = PaymentTerms(type="upwork_hourly", review_days=terms.review_days if terms else None)
    else:
        result = (terms or PaymentTerms(type="upwork_escrow", advance_percent=0)).model_copy(update={"type": "upwork_escrow"})
    if result.type == "upwork_hourly" and result.weekly_hours_limit is None and weekly_hours and weekly_hours > 0:
        result = result.model_copy(update={"weekly_hours_limit": min(math.ceil(weekly_hours), 80)})
    return result


TermsSource = Literal["request", "proposal", "upwork", "escrow_constraints", "constraint_text", "method", "planning"]


@dataclass(frozen=True)
class ResolvedTerms:
    """text is the sentence Pricing prints; terms is None for the free-text escrow,
    no-deposit and substantial-completion parses.
    """

    terms: PaymentTerms | None
    text: str
    source: TermsSource
