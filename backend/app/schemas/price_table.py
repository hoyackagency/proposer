"""The Prices table of a proposal: its lines with hours and its added items, read and saved as one, and the lines the
assistant suggests for it. Money and quantities are Decimal here and plain numbers in JSON."""

from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints

from app.schemas.estimation_method import Num
from app.schemas.gov import StrictModel
from app.schemas.quote import Billing, ItemKind, QuoteTerms

LineName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Unit = Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)]
MAX_HOUR_LINES, MAX_ITEMS = 60, 200


class HourLineRead(StrictModel):
    """`rate`: an hourly rate of this line's own; null and the table's `rate` counts. `amount`: null while the price of the
    work is not shown, or does not follow from these hours."""

    key: str
    name: str
    scope: str
    hours: float
    rate: float | None
    amount: float | None


class PriceItemRead(StrictModel):
    id: UUID
    name: str
    quantity: float
    unit: str
    unit_price: float
    billing: Billing
    kind: ItemKind
    amount: float
    optional: bool
    free: bool
    check_quantity: bool


class PriceTableRead(StrictModel):
    """way: typed, and there are no lines with hours; hidden, and those show no price; else hourly. rate: what an hour costs
    where a line has no rate of its own. old_rate: the rate the proposal's text and files still have, when a person chose
    another one since; the next save, also one that changes nothing else, prices the hours at `rate`. text_by_hand: a person
    changed the text of Pricing, and other hours, rates or names write it again. hours_refused: why the lines with hours cannot be changed here. replaces: what
    comes to an end when they are, in the words the page shows. busy: why nothing can be saved at the moment. weeks: how
    long the hours take now. terms: how long what recurs runs. terms_said: false while nobody ever said it, so
    that they are only the ones every workspace starts with. version: sent back with a save, which is refused when somebody changed
    the prices in between."""

    version: str
    way: Literal["hourly", "typed", "hidden"]
    rate: float | None
    old_rate: float | None = None
    hours: list[HourLineRead]
    text_by_hand: bool = False
    hours_refused: str | None = None
    replaces: str | None = None
    weeks: int | None = None
    items: list[PriceItemRead]
    busy: str | None = None
    terms: QuoteTerms = Field(default_factory=QuoteTerms)
    terms_said: bool = True


class HourLineWrite(StrictModel):
    """`key`: the line it was; null for a new one. `scope`: what the line covers; null leaves it as it is. `rate`: what an
    hour of this line costs; null is the table's rate. The same rate on every line becomes the rate of the proposal."""

    key: str | None = Field(default=None, max_length=200)
    name: LineName
    scope: str | None = Field(default=None, max_length=4000)
    hours: Num = Field(ge=0, le=100_000, max_digits=8, decimal_places=2)
    rate: Num | None = Field(default=None, gt=0, le=10_000, max_digits=7, decimal_places=2)


class PriceItemWrite(StrictModel):
    """`id`: the item it was; null for a new one, which may come from the price list (`item_id`). `quantity_ok`: a person
    says that the quantity is right as it is."""

    id: UUID | None = None
    item_id: UUID | None = None
    name: LineName
    quantity: Num = Field(gt=0, le=10_000_000, max_digits=12, decimal_places=4)
    unit: Unit = "each"
    unit_price: Num = Field(ge=0, le=1_000_000_000, max_digits=12, decimal_places=2)
    billing: Billing = "one_time"
    quantity_ok: bool = False


class PriceTableWrite(StrictModel):
    """The whole table in its order. A line that is left out is removed. `terms`: how long what recurs runs, when the
    person said it; without them they stay. All of it is saved, or nothing."""

    version: str = Field(min_length=1, max_length=64)
    hours: list[HourLineWrite] = Field(max_length=MAX_HOUR_LINES)
    items: list[PriceItemWrite] = Field(max_length=MAX_ITEMS)
    terms: QuoteTerms | None = None


class LineToSuggestFor(StrictModel):
    """A line as the person has it on the screen, saved or not. `ref` is the page's own name for it."""

    ref: str = Field(min_length=1, max_length=80)
    kind: Literal["hours", "item"]
    name: str = Field(max_length=200)
    quantity: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    unit: str = Field(default="", max_length=40)
    price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    billing: Billing = "one_time"


class SuggestPricesRequest(StrictModel):
    """`only`: the ref of the one line to look at; null for the whole table."""

    lines: list[LineToSuggestFor] = Field(default_factory=list, max_length=MAX_HOUR_LINES + MAX_ITEMS)
    only: str | None = Field(default=None, max_length=80)
    instruction: str = Field(default="", max_length=500)


class SuggestedPrice(StrictModel):
    """A line the assistant proposes. Nothing of it is saved. `ref`: the line it would change; null for a new one.
    `price`: a rate for hours, a price for an item; null leaves the one there is, or the person fills it in."""

    ref: str | None
    kind: Literal["hours", "item"]
    name: str
    quantity: float
    unit: str
    price: float | None
    billing: Billing
    why: str


class SuggestedPrices(StrictModel):
    lines: list[SuggestedPrice]
