from typing import Literal

from pydantic import BaseModel, Field


class PaymentTerms(BaseModel):
    """Structured payment terms; when set on a proposal they replace parsing of free-text constraints."""

    type: Literal["upwork_escrow", "deposit_monthly", "substantial_completion", "net"]
    advance_percent: float = Field(default=20, ge=0, le=100)
    review_days: int | None = Field(default=None, ge=1, le=90)
    net_days: int | None = Field(default=None, ge=1, le=180)
