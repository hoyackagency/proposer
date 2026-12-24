"""An offer: a percent off the project, items given for free, and the day the offer ends (plan 17-11).

Free, a hidden price and a price of 0 are three different things. Only a stored offer makes an item free; nothing here
or in the services reads a price of 0 to decide it. Percents are strings, so no float ever holds one."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LABEL_MAX = 60
GIVE_AWAY = "To give this away, mark it as free."


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _label(value: str | None) -> str | None:
    return " ".join(value.replace("|", " ").split()) or None if value else None


class LineOfferWrite(_Strict):
    """An item a person gives for free. show_value: the client also reads what it normally costs."""

    kind: Literal["free"] = "free"
    show_value: bool = True
    label: str | None = Field(default=None, max_length=LABEL_MAX)

    _clean = field_validator("label")(_label)

    @model_validator(mode="after")
    def _label_beside_a_value(self) -> "LineOfferWrite":
        if self.label and not self.show_value:
            raise ValueError("A label needs the normal price beside it. Show the normal price, or leave the label out.")
        return self


class ProjectDiscount(_Strict):
    """A percent off the project price and off the one-time items with no offer of their own."""

    kind: Literal["percent"] = "percent"
    value: str = Field(description="Above 0 and below 100, two decimals at most, such as '10' or '12.5'.")
    label: str | None = Field(default=None, max_length=LABEL_MAX)

    _clean = field_validator("label")(_label)

    @field_validator("value")
    @classmethod
    def _percent(cls, value: str) -> str:
        try:
            percent = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError("Enter a percent, such as 10") from None
        if not percent.is_finite() or percent <= 0:
            raise ValueError("The discount must be above 0%")
        if percent >= 100:
            raise ValueError(GIVE_AWAY)
        if percent != percent.quantize(Decimal("0.01")):
            raise ValueError("Use two decimals at most")
        return format(percent.quantize(Decimal("0.01")), "f")


class ProposalOfferWrite(_Strict):
    """The project discount and the last day of the whole offer; either may be empty, not both."""

    discount: ProjectDiscount | None = None
    ends_on: date | None = None


class _Granted(BaseModel):
    """Who granted it and when; the server sets both."""

    granted_by: str | None = None
    granted_at: datetime | None = None


class LineOffer(LineOfferWrite, _Granted):
    pass


class ProposalOffer(ProposalOfferWrite, _Granted):
    pass


class AcceptanceWrite(_Strict):
    """How the client accepted. price is asked for only when they accepted after the offer had ended."""

    accepted_on: date | None = Field(default=None, description="The day the client accepted; omit for today.")
    price: Literal["offer", "regular"] | None = None
    quote_version: int | None = Field(default=None, ge=1, description="The copy the client accepted: a version that was exported or sent.")
    current_offer: bool = Field(default=False, description=(
        "The client accepted the offer as it is on the proposal now, not the one in the last copy."))

    @model_validator(mode="after")
    def _one_offer(self) -> "AcceptanceWrite":
        if self.current_offer and self.quote_version is not None:
            raise ValueError("Name the copy the client accepted or the offer as it is now, not both.")
        return self


class Acceptance(BaseModel):
    accepted_on: date
    price: Literal["offer", "regular"] | None = None  # None: the proposal had no offer
    quote_version: int | None = None
    recorded_by: str | None = None
    recorded_at: datetime | None = None
