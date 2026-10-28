from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, model_serializer, model_validator


class PaymentTerms(BaseModel):
    """Structured payment terms; when set on a proposal they replace parsing of free-text constraints."""

    type: Literal["upwork_escrow", "deposit_monthly", "substantial_completion", "net", "monthly_fee"]
    advance_percent: float = Field(default=20, ge=0, le=100)
    review_days: int | None = Field(default=None, ge=1, le=90)
    net_days: int | None = Field(default=None, ge=1, le=180)
    monthly_amount: float | None = Field(default=None, gt=0)
    term_months: int | None = Field(default=None, ge=1, le=120)
    monthly_ceiling: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def require_monthly_fee_amount_and_term(self) -> "PaymentTerms":
        if self.type == "monthly_fee" and (self.monthly_amount is None or self.term_months is None):
            raise ValueError("monthly_fee terms need monthly_amount and term_months")
        return self

    @model_serializer(mode="wrap")
    def _omit_unset_monthly_fields(self, handler):
        data = handler(self)
        for key in ("monthly_amount", "term_months", "monthly_ceiling"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


TermsSource = Literal["request", "proposal", "upwork", "escrow_constraints", "constraint_text", "method", "planning"]


@dataclass(frozen=True)
class ResolvedTerms:
    """text is the sentence Pricing prints; terms is None for the free-text escrow,
    no-deposit and substantial-completion parses.
    """

    terms: PaymentTerms | None
    text: str
    source: TermsSource
