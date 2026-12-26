"""Request and response models for quote lines, the item catalog and quote terms.

Money and quantities are Decimal columns in the database and floats in JSON. The kind/billing rule lives once, in
check_kind_billing, and every schema that carries both fields calls it.
"""
from datetime import date, datetime
from typing import ClassVar, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, field_validator, model_validator

from app.schemas.gov import StrictModel
from app.schemas.offers import LineOffer, ProjectDiscount

ItemKind = Literal["recurring_service", "one_time_fee", "physical_good", "digital_good", "usage"]
Billing = Literal["one_time", "monthly", "quarterly", "semiannual", "annual", "usage"]
Renewal = Literal["renew", "month_to_month", "end"]
DepositBasis = Literal["labor_only", "one_time_percent", "contract_value_percent", "recurring_periods"]
DepositPeriod = Literal["month", "quarter", "half", "year"]
Requirement = Literal["required", "optional"]

MONTHS_PER_PERIOD = {"monthly": 1, "quarterly": 3, "semiannual": 6, "annual": 12}
DEPOSIT_MONTHS = {"month": 1, "quarter": 3, "half": 6, "year": 12}

_RECURRING = tuple(MONTHS_PER_PERIOD)


def check_kind_billing(kind: str, billing: str) -> None:
    """Raise ValueError unless this kind of item can be billed this way."""
    if kind == "recurring_service":
        allowed: tuple[str, ...] = _RECURRING
    elif kind in ("one_time_fee", "physical_good"):
        allowed = ("one_time",)
    elif kind == "digital_good":
        allowed = ("one_time", *_RECURRING)
    elif kind == "usage":
        allowed = ("usage",)
    else:
        raise ValueError(f"unknown item kind: {kind}")
    if billing not in allowed:
        raise ValueError(f"{kind} cannot be billed {billing}; allowed: {', '.join(allowed)}")


def _scope_ref(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("scope_ref must not be blank")
    return value


def _sku(value):
    """Strip a SKU; blank means no SKU."""
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


class _ReadModel(StrictModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class QuoteTerms(StrictModel):
    term_months: int = Field(default=12, ge=1, le=120)
    renewal: Renewal = "renew"
    deposit_basis: DepositBasis = "labor_only"
    # Required when deposit_basis is "recurring_periods", and must be None otherwise.
    deposit_period: DepositPeriod | None = None

    @model_validator(mode="after")
    def _deposit_period_rule(self):
        if self.deposit_basis == "recurring_periods" and self.deposit_period is None:
            raise ValueError("deposit_period is required when deposit_basis is recurring_periods")
        if self.deposit_basis != "recurring_periods" and self.deposit_period is not None:
            raise ValueError("deposit_period is only allowed when deposit_basis is recurring_periods")
        return self


class CatalogItemCreate(StrictModel):
    sku: str | None = Field(default=None, min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    kind: ItemKind
    unit: str = Field(default="each", max_length=40)
    billing: Billing
    unit_price: float = Field(ge=0, allow_inf_nan=False)
    unit_cost: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    target_margin: float | None = Field(default=None, ge=0, lt=1, allow_inf_nan=False)
    taxable: bool = False
    default_term_months: int | None = Field(default=None, ge=1, le=120)
    deposit_included: bool = True
    active: bool = True
    source: str = "manual"

    _sku = field_validator("sku", mode="before")(_sku)

    @model_validator(mode="after")
    def _kind_billing(self):
        check_kind_billing(self.kind, self.billing)
        return self


class CatalogItemUpdate(StrictModel):
    NULLABLE: ClassVar[frozenset[str]] = frozenset({"sku", "unit_cost", "target_margin", "default_term_months"})

    sku: str | None = Field(default=None, min_length=1, max_length=80)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    kind: ItemKind | None = None
    unit: str | None = Field(default=None, max_length=40)
    billing: Billing | None = None
    unit_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    unit_cost: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    target_margin: float | None = Field(default=None, ge=0, lt=1, allow_inf_nan=False)
    taxable: bool | None = None
    default_term_months: int | None = Field(default=None, ge=1, le=120)
    deposit_included: bool | None = None
    active: bool | None = None
    source: str | None = None

    _sku = field_validator("sku", mode="before")(_sku)

    @model_validator(mode="after")
    def _kind_billing(self):
        # PATCH semantics: a field not sent is unchanged; sku, unit_cost, target_margin and default_term_months sent as null are
        # cleared, and every other field refuses null. A change to only one of kind/billing is checked against the
        # stored row by the service that applies it.
        for name in self.model_fields_set - self.NULLABLE:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        if self.kind is not None and self.billing is not None:
            check_kind_billing(self.kind, self.billing)
        return self


class CatalogItemRead(_ReadModel):
    id: UUID
    sku: str | None
    name: str
    description: str
    kind: ItemKind
    unit: str
    billing: Billing
    unit_price: float
    unit_cost: float | None
    target_margin: float | None
    taxable: bool
    default_term_months: int | None
    deposit_included: bool
    active: bool
    source: str
    created_at: datetime
    updated_at: datetime


class OfferingItemWrite(StrictModel):
    item_id: UUID
    quantity: float = Field(default=1, gt=0, allow_inf_nan=False)
    requirement: Requirement = "required"
    position: int = 0
    scope_note: str = ""
    unit_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    term_months: int | None = Field(default=None, ge=1, le=120)


class OfferingItemRead(_ReadModel):
    id: UUID
    offering_id: UUID
    item_id: UUID
    quantity: float
    requirement: Requirement
    position: int
    scope_note: str
    unit_price: float | None
    term_months: int | None


class OfferingItemDetail(OfferingItemRead):
    """A mapping with its catalog item embedded."""

    item: CatalogItemRead


class TablePrice(StrictModel):
    """One firm price of a service's price table, as the price item it becomes."""

    name: str = Field(min_length=1, max_length=200)
    unit_price: float = Field(gt=0, lt=1_000_000_000, allow_inf_nan=False)
    unit: str = Field(default="each", min_length=1, max_length=40)
    billing: Literal["one_time", "monthly", "quarterly", "annual"]


class TablePrices(StrictModel):
    """The question "Put these prices on quotes?" for one service. Without `prices` there is nothing to ask. `left_out`:
    the rows that stay a guide, by the hour or not one firm price. `answer`: what was said before."""

    answer: Literal["yes", "no"] | None = None
    prices: list[TablePrice] = []
    left_out: list[str] = []


class TablePricesAnswer(StrictModel):
    """`prices` are the ones to put on quotes, as the person saw them. An empty list is a no."""

    prices: list[TablePrice] = Field(max_length=200)


class OfferedItem(StrictModel):
    name: str
    quantity: float
    unit: str
    billing: Billing
    unit_price: float


class OfferedItems(StrictModel):
    """What "Add offering items" would put on this quote now. Nothing is added by reading it."""

    service: str | None = None
    items: list[OfferedItem] = []


class QuoteLineCreate(StrictModel):
    """A line from a catalog item (item_id plus optional overrides) or from the full field set; scope_ref is
    required in both forms."""

    item_id: UUID | None = None
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    kind: ItemKind | None = None
    unit: str | None = Field(default=None, max_length=40)
    billing: Billing | None = None
    quantity: float = Field(default=1, gt=0, allow_inf_nan=False)
    unit_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    unit_cost: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    taxable: bool | None = None
    term_months: int | None = Field(default=None, ge=1, le=120)
    deposit_included: bool | None = None
    optional: bool = False
    quantity_basis: str = "manual"
    scope_ref: str = Field(min_length=1, max_length=500)
    clin: str | None = None
    position: int | None = None

    _scope_ref = field_validator("scope_ref")(_scope_ref)

    @model_validator(mode="after")
    def _form(self):
        if self.item_id is None:
            missing = [f for f in ("name", "kind", "billing", "unit_price") if getattr(self, f) is None]
            if missing:
                raise ValueError(f"without item_id a line needs: {', '.join(missing)}")
        if self.kind is not None and self.billing is not None:
            check_kind_billing(self.kind, self.billing)
        return self


class QuoteLineUpdate(StrictModel):
    NULLABLE: ClassVar[frozenset[str]] = frozenset({"unit_cost", "term_months", "clin"})

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    kind: ItemKind | None = None
    unit: str | None = Field(default=None, max_length=40)
    billing: Billing | None = None
    quantity: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    unit_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    unit_cost: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    taxable: bool | None = None
    term_months: int | None = Field(default=None, ge=1, le=120)
    deposit_included: bool | None = None
    optional: bool | None = None
    quantity_basis: str | None = None
    scope_ref: str | None = Field(default=None, min_length=1, max_length=500)
    clin: str | None = None
    position: int | None = None

    _scope_ref = field_validator("scope_ref")(_scope_ref)

    @model_validator(mode="after")
    def _kind_billing(self):
        # PATCH semantics: a field not sent is unchanged; unit_cost, term_months and clin sent as null are cleared, and
        # every other field refuses null. A change to only one of kind/billing is checked against the stored row by
        # the service that applies it.
        for name in self.model_fields_set - self.NULLABLE:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        if self.kind is not None and self.billing is not None:
            check_kind_billing(self.kind, self.billing)
        return self


class QuoteLineRead(_ReadModel):
    """The internal view: includes unit_cost, which never reaches a client-facing document."""

    id: UUID
    proposal_id: UUID
    item_id: UUID | None
    position: int
    name: str
    description: str
    kind: ItemKind
    unit: str
    billing: Billing
    quantity: float
    unit_price: float
    unit_cost: float | None
    taxable: bool
    term_months: int | None
    deposit_included: bool
    optional: bool
    quantity_basis: str
    scope_ref: str
    clin: str | None
    check_quantity: bool = False  # a price per unit whose quantity nobody has saved yet


class QuoteVersionRead(_ReadModel):
    id: UUID
    proposal_id: UUID
    number: int
    reason: str
    draft_run_id: UUID | None
    content_json: str
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime


class QuoteVersionSummary(_ReadModel):
    """A version without its content, for the list."""
    id: UUID
    proposal_id: UUID
    number: int
    reason: str
    draft_run_id: UUID | None
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime


class QuoteVersionCreate(StrictModel):
    reason: str = Field(default="manual", min_length=1, max_length=200)


class QuoteOrder(StrictModel):
    line_ids: list[UUID]


class QuoteLineOut(_ReadModel):
    """One line of GET /quote: a stored line (id and unit_cost set) or a projected labor line (both null).

    Amounts are floats in JSON. unit_cost is internal and never reaches a client-facing document."""

    id: UUID | None
    kind: str
    name: str
    description: str
    unit: str
    billing: str
    quantity: float
    unit_price: float
    unit_cost: float | None
    amount: float
    term_months: int | None
    periods: int | None
    contract_value: float
    taxable: bool
    deposit_included: bool
    optional: bool
    quantity_basis: str
    scope_ref: str
    clin: str | None
    offer: LineOffer | None = None  # a person gave this item for free; a price of 0 alone never means that
    check_quantity: bool = False  # a price per unit whose quantity nobody has saved yet


class QuoteTotalsOut(_ReadModel):
    labor_total: float
    one_time_lines: float
    one_time_total: float
    monthly_recurring: float
    annual_recurring: float
    first_year_total: float
    contract_value: float
    term_months: int
    labor_deposit: float
    lines_deposit: float
    due_at_signing: float
    advance_percent: float
    has_taxable: bool


class QuotePresetOut(_ReadModel):
    label: str
    terms: QuoteTerms


class HoursAllowance(_ReadModel):
    """The hours an automatic price covers above the expected ones, for the firm only: the percentage is that estimate's
    own. No client-facing text, frozen quote or review packet carries it."""

    expected_hours: float
    percent: float
    priced_hours: float
    text: str


class QuoteSummaryOut(_ReadModel):
    """The money the client reads, word for word as the files print it: one column, or with the offer and at the regular
    price. offers are the rows of the offer table: what it is, what it applies to, what the client saves."""

    header: list[str]
    rows: list[list[str]]
    offers: list[list[str]]


class OffersOut(_ReadModel):
    """The offer on a proposal. problem says why a saved export is refused now; discount_refused why this proposal
    cannot carry a discount on the project at all. totals, summary and price_words (QuoteRead.price_words with the offer)
    are null without an offer."""

    discount: ProjectDiscount | None = None
    ends_on: date | None = None
    granted_by: str | None = None
    granted_at: datetime | None = None
    project_saving: float = 0
    discount_refused: str | None = None
    problem: str | None = None
    problem_code: str | None = None
    totals: QuoteTotalsOut | None = None
    summary: QuoteSummaryOut | None = None
    price_words: str | None = None


class QuoteRead(_ReadModel):
    """prices_hidden is the choice saved with the latest draft: its labor lines and labor total are left out, not free.
    hide_source is where the rate of 0 that hides prices is set now (null: prices show); "proposal" also covers a 0 sent
    with the write of the latest draft. They differ until the draft's Pricing is regenerated. hours_allowance is null unless
    an automatic price applies to the draft and covers more than the expected hours. prices_typed: the latest draft's
    prices are the ones a person types as quote items, so there are no labor lines at all. file_has_old_prices: an item, the
    terms, the offer or another price changed after the newest file was made; false without a file. price_words: the price
    before an offer as the files say it, such as "$7,250.00 once and $300.00 a month for 12 months"; null without a price.
    terms_open: something recurs and nobody ever said for how long, so `terms` are only the ones every workspace starts with."""

    lines: list[QuoteLineOut]
    terms: QuoteTerms
    totals: QuoteTotalsOut
    presets: list[QuotePresetOut]
    prices_hidden: bool = False
    hide_source: Literal["proposal", "client", "workspace"] | None = None
    hours_allowance: HoursAllowance | None = None
    offers: OffersOut = Field(default_factory=OffersOut)
    prices_typed: bool = False
    file_has_old_prices: bool = False
    price_words: str | None = None
    terms_open: bool = False


QUOTE_PRESETS: tuple[QuotePresetOut, ...] = (
    QuotePresetOut(label="Project only", terms=QuoteTerms(deposit_basis="labor_only")),
    QuotePresetOut(label="Managed service, first month up front",
                   terms=QuoteTerms(term_months=12, renewal="renew", deposit_basis="recurring_periods",
                                    deposit_period="month")),
    QuotePresetOut(label="Hardware and install, deposit on goods", terms=QuoteTerms(deposit_basis="one_time_percent")),
)
