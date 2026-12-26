"""How a proposal's prices are made, and the low and high a person typed for its hours."""

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.estimation_method import EstimateItem, EstimationMethod
from app.schemas.invoice_days import InvoiceDays

_STRICT = ConfigDict(extra="forbid")

PriceWay = Literal["hourly", "typed", "hidden"]
RangeKind = Literal["whole", "each"]
Hours = Field(ge=0, le=100_000, max_digits=9, decimal_places=2)


class PriceChoice(BaseModel):
    """hourly: hours at a rate (`rate`, or the client's or the workspace's). typed: the person types the prices as quote
    items. hidden: prices worked out from hours are not shown. workspace: no answer of its own any more."""

    model_config = _STRICT

    way: PriceWay | Literal["workspace"]
    rate: float | None = Field(default=None, gt=0, le=10_000)

    @model_validator(mode="after")
    def _rate_with_hours(self) -> "PriceChoice":
        if self.rate is not None and self.way != "hourly":
            raise ValueError("A rate goes only with prices by the hour.")
        return self


class HoursRangeRow(BaseModel):
    model_config = _STRICT

    key: str = Field(min_length=1, max_length=200)  # a part's key, or "whole"
    low: Decimal = Hours
    high: Decimal = Hours


class HoursRangeUpdate(BaseModel):
    """An empty `rows` takes the range away."""

    model_config = _STRICT

    kind: RangeKind
    rows: list[HoursRangeRow] = Field(max_length=200)


class HoursPartRead(BaseModel):
    key: str
    name: str
    expected: float


class HoursRowRead(BaseModel):
    key: str
    low: float
    high: float


class HoursRangeRead(BaseModel):
    """`parts` are the proposal's hours now; `kind` and `rows` the saved range (null: none, or its hours have changed)."""

    expected: float
    priced: float
    parts: list[HoursPartRead]
    kind: RangeKind | None = None
    rows: list[HoursRowRead] = []
    hours_changed: bool = False
    warning: str | None = None


class EstimateRead(BaseModel):
    """way: how this proposal's prices are made now; null when nobody has said and there is no rate, so the page asks.
    level: where that was chosen. typed_refused: why the prices cannot be typed here. regenerate: the draft was written
    another way, so its Pricing has to be regenerated. hours: null when there are no hours to give a low and a high for.
    own: the proposal has an answer of its own. workspace_way: how its prices are made without one; null without a rate.
    start_date: the day a person typed for the start of the work; null and weeks print. start_refused: why none can be typed."""

    way: PriceWay | None
    level: Literal["proposal", "client", "workspace"] | None
    rate: float | None
    own: bool
    workspace_way: PriceWay | None
    typed_refused: str | None
    regenerate: bool
    hours: HoursRangeRead | None
    start_date: date | None = None
    start_refused: str | None = None
    # When this proposal's monthly invoices go out; null for a proposal from before the choice, which keeps its invoice
    # days until a person chooses. invoice_days_refused: why it cannot be changed. next_invoices: the invoices this choice
    # gives with the typed start date, each as one line ("March 1: $5,824.00 for February 10 to 28"); empty without a
    # start date or without monthly invoices. invoice_rule: the rule in words. Both name how a part month is charged
    # ("by calendar days") only where it is not the default.
    invoice_days: InvoiceDays | None = None
    invoice_days_refused: str | None = None
    next_invoices: list[str] = []
    invoice_rule: str | None = None


class InvoiceDaysUpdate(BaseModel):
    """When this proposal's monthly invoices go out."""

    model_config = _STRICT

    invoice_days: InvoiceDays


class StartDateUpdate(BaseModel):
    """The first day of the work, or null to go back to weeks."""

    model_config = _STRICT

    start_date: date | None


class EstimateFigures(BaseModel):
    """`items`: hours of each item, adding up to `hours`. No price: there is no rate, or prices are hidden."""

    hours: float | None
    price: float | None
    weeks: float | None
    items: dict[str, float]


class MethodEstimateWrite(BaseModel):
    model_config = _STRICT

    method: EstimationMethod
    items: list[EstimateItem] = Field(min_length=1, max_length=300)
    show_comparison: bool = False  # show the client the job without and with AI


class MethodEstimateRead(BaseModel):
    """`used`: the draft's price comes from it, at `rate`; `live_rate` is the rate the proposal has now. `from_plan`: the
    plan's tasks and points, not used yet, and `plan_hours_per_point` is what the plan and its price count for a point. `missing` names the numbers to fill in; then there are no figures."""

    method: EstimationMethod
    items: list[EstimateItem]
    rate: float | None
    live_rate: float | None = None
    used: bool = False
    from_plan: bool = False
    plan_hours_per_point: float | None = None
    show_comparison: bool = False
    missing: list[str] = []
    without_ai: EstimateFigures | None = None
    with_ai: EstimateFigures | None = None
