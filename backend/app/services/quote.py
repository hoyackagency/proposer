"""Quote math: the labor projection, stored lines, totals and the due-at-signing amount.

Pure functions: no session, no I/O. Every renderer, check and frozen version computes from here. Money is Decimal,
rounded half-up to cents at each result (the rule of app/services/pricing/money.py, kept in Decimal here because that
helper returns a float). Milestone estimates and the pricing model's total_budget are used as stored, never recomputed.
"""
import math
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.schemas.payment_terms import PaymentTerms
from app.schemas.quote import DEPOSIT_MONTHS, MONTHS_PER_PERIOD, QuoteTerms

ZERO = Decimal("0.00")
_CENT = Decimal("0.01")


@dataclass(frozen=True)
class QuoteLineView:
    id: str | None  # None for projected labor lines
    kind: str  # "labor" for projected lines
    name: str
    description: str
    unit: str
    billing: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal  # per billing period; for labor, the milestone estimate
    term_months: int | None
    periods: int | None
    contract_value: Decimal
    taxable: bool
    deposit_included: bool
    optional: bool
    quantity_basis: str
    scope_ref: str
    clin: str | None


@dataclass(frozen=True)
class QuoteTotals:
    labor_total: Decimal
    one_time_lines: Decimal
    one_time_total: Decimal
    monthly_recurring: Decimal
    annual_recurring: Decimal
    first_year_total: Decimal
    contract_value: Decimal
    term_months: int
    labor_deposit: Decimal
    lines_deposit: Decimal
    due_at_signing: Decimal
    advance_percent: Decimal
    has_taxable: bool


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _dec(value: float | int | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def has_quote(proposal) -> bool:
    return len(proposal.quote_lines) > 0


def effective_terms(proposal, draft) -> QuoteTerms:
    stored = proposal.quote_terms
    if stored is not None:
        return stored
    term = draft.pricing_model.engagement_term if draft is not None and draft.pricing_model is not None else None
    if term is not None and term.initial_months:
        return QuoteTerms(term_months=term.initial_months, renewal=term.then)
    return QuoteTerms()


def labor_lines(draft) -> list[QuoteLineView]:
    model = draft.pricing_model if draft is not None else None
    if model is None:
        return []
    basis = f"engine:{draft.engine_run_id}" if draft.engine_run_id else "pricing_model"
    rate = _cents(_dec(model.billing_rate))
    views = []
    for milestone in model.milestones:
        amount = _cents(_dec(milestone.estimate))
        views.append(QuoteLineView(
            id=None, kind="labor", name=milestone.milestone, description="", unit="hour", billing="one_time",
            quantity=_dec(milestone.hours), unit_price=rate, amount=amount, term_months=None, periods=None,
            contract_value=amount, taxable=False, deposit_included=True, optional=False, quantity_basis=basis,
            scope_ref=milestone.scope, clin=None))
    return views


def stored_lines(proposal, terms: QuoteTerms) -> list[QuoteLineView]:
    """Every stored line, optional and usage ones included; totals() decides which count."""
    views = []
    for line in proposal.quote_lines:
        amount = _cents(_dec(line.quantity) * _dec(line.unit_price))
        term, periods, contract = None, None, amount
        if line.billing in MONTHS_PER_PERIOD:
            term = line.term_months or terms.term_months
            periods = math.ceil(term / MONTHS_PER_PERIOD[line.billing])
            contract = _cents(amount * periods)
        elif line.billing == "usage":
            contract = ZERO
        views.append(QuoteLineView(
            id=str(line.id), kind=line.kind, name=line.name, description=line.description, unit=line.unit,
            billing=line.billing, quantity=_dec(line.quantity), unit_price=_dec(line.unit_price), amount=amount,
            term_months=term, periods=periods, contract_value=contract, taxable=line.taxable,
            deposit_included=line.deposit_included, optional=line.optional, quantity_basis=line.quantity_basis,
            scope_ref=line.scope_ref, clin=line.clin))
    return views


def _advance_percent(proposal, draft) -> Decimal:
    schedule = (draft.engagement or {}).get("schedule") if draft is not None else None
    terms: PaymentTerms | None = schedule.terms if schedule is not None else None
    if terms is None and draft is not None and draft.pricing_model is not None:
        terms = draft.pricing_model.payment_terms
    if terms is None and proposal.payment_terms:
        terms = PaymentTerms.model_validate(proposal.payment_terms)
    return _dec(terms.advance_percent) if terms is not None else Decimal(0)


def _labor_deposit(draft) -> Decimal:
    schedule = (draft.engagement or {}).get("schedule") if draft is not None else None
    for invoice in (schedule.invoices if schedule is not None else []):
        if invoice.label == "Deposit":
            return _cents(_dec(invoice.amount))
    return ZERO


def totals(proposal, draft) -> QuoteTotals:
    terms = effective_terms(proposal, draft)
    model = draft.pricing_model if draft is not None else None
    labor_total = _cents(_dec(model.total_budget)) if model is not None else ZERO
    counted = [v for v in stored_lines(proposal, terms) if not v.optional and v.billing != "usage"]
    one_time = [v for v in counted if v.billing == "one_time"]
    recurring = [v for v in counted if v.billing in MONTHS_PER_PERIOD]

    one_time_lines = sum((v.amount for v in one_time), ZERO)
    one_time_total = labor_total + one_time_lines
    annual = sum((v.amount * (12 // MONTHS_PER_PERIOD[v.billing]) for v in recurring), ZERO)
    first_year = one_time_total + sum(
        (v.amount * min(v.periods, 12 // MONTHS_PER_PERIOD[v.billing]) for v in recurring), ZERO)
    contract_value = one_time_total + sum((v.contract_value for v in recurring), ZERO)
    term_months = max((v.term_months for v in recurring), default=terms.term_months)

    advance = _advance_percent(proposal, draft)
    labor_deposit = _labor_deposit(draft)
    lines_deposit = _lines_deposit(terms, advance, [v for v in one_time if v.deposit_included],
                                   [v for v in recurring if v.deposit_included])
    return QuoteTotals(
        labor_total=labor_total, one_time_lines=one_time_lines, one_time_total=one_time_total,
        monthly_recurring=_cents(annual / 12), annual_recurring=annual, first_year_total=first_year,
        contract_value=contract_value, term_months=term_months, labor_deposit=labor_deposit,
        lines_deposit=lines_deposit, due_at_signing=labor_deposit + lines_deposit, advance_percent=advance,
        has_taxable=any(v.taxable for v in counted))


def _lines_deposit(terms: QuoteTerms, advance: Decimal, one_time: list[QuoteLineView],
                   recurring: list[QuoteLineView]) -> Decimal:
    def percent(amount: Decimal) -> Decimal:
        return _cents(amount * advance / 100)

    one_time_sum = sum((v.amount for v in one_time), ZERO)
    if terms.deposit_basis == "labor_only":
        return ZERO
    if terms.deposit_basis == "one_time_percent":
        return percent(one_time_sum)
    if terms.deposit_basis == "contract_value_percent":
        return percent(one_time_sum + sum((v.contract_value for v in recurring), ZERO))
    months = DEPOSIT_MONTHS[terms.deposit_period]
    periodic = sum(
        (min(_cents(v.amount / MONTHS_PER_PERIOD[v.billing] * months), v.contract_value) for v in recurring), ZERO)
    return percent(one_time_sum) + periodic
