"""Quote math: the labor projection, stored lines, totals and the due-at-signing amount.

Pure functions: no session, no I/O. Every renderer, check and frozen version computes from here. Money is Decimal,
rounded half-up to cents at each result (the rule of app/services/pricing/money.py, kept in Decimal here because that
helper returns a float). Milestone estimates and the pricing model's total_budget are used as stored, never recomputed.
"""
import hashlib
import json
import math
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.schemas.payment_terms import UPWORK_TYPES, PaymentTerms
from app.schemas.quote import DEPOSIT_MONTHS, MONTHS_PER_PERIOD, QuoteTerms

ZERO = Decimal("0.00")
_CENT = Decimal("0.01")
QUOTE_MAX_TERM_MONTHS = 120  # the upper bound of QuoteTerms.term_months
# Printed before the quote tables when the draft hides its prices: the items keep theirs.
ITEMS_ONLY = ("The amounts below cover only the items listed. They do not include the work described above, whose price is "
              "not stated here.")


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


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def writer_fact_lines(proposal) -> list[str]:
    """The writer's view of the stored lines: names, quantities, billing and scope. Never a price, cost or total."""
    if not has_quote(proposal):
        return []
    out = ["Quote lines priced by the app (do not restate their amounts, do not add them to the hours estimate, "
           "do not invent others):"]
    stored_terms = proposal.quote_terms is not None
    # Without stored terms the rendered term comes from the draft, which is not known here: name months only when the
    # proposal's terms or the line itself set them.
    for line, v in zip(proposal.quote_lines, stored_lines(proposal, effective_terms(proposal, None))):
        name = f"{v.name} (optional)" if v.optional else v.name
        if v.billing == "usage":
            facts = f"estimated {_plain(v.quantity)} {v.unit}, billed on actual usage"
        elif v.billing == "one_time":
            facts = f"{_plain(v.quantity)} {v.unit}, one-time"
        else:
            months = f", {v.term_months} months" if stored_terms or line.term_months else ""
            facts = f"{_plain(v.quantity)} {v.unit}, {v.billing.lower()}{months}"
        out.append(f"- {name}: {facts}. Scope: {v.scope_ref}")
    return out


def effective_terms(proposal, draft) -> QuoteTerms:
    stored = proposal.quote_terms
    if stored is not None:
        return stored
    term = draft.pricing_model.engagement_term if draft is not None and draft.pricing_model is not None else None
    if term is not None and term.initial_months and term.initial_months <= QUOTE_MAX_TERM_MONTHS:
        return QuoteTerms(term_months=term.initial_months, renewal=term.then)
    from app.services.defaults_snapshot import snapshot_quote_terms  # deferred: a top-level import would be circular

    terms = snapshot_quote_terms(proposal)
    if _types_prices(draft) and terms.deposit_basis == "labor_only":
        # There is no hourly price a deposit could be a part of: the workspace's percent counts for the one-time items.
        return terms.model_copy(update={"deposit_basis": "one_time_percent"})
    return terms


def _hides_prices(draft) -> bool:
    from app.services.commercial import draft_hides_prices  # deferred: a top-level import would be circular

    return draft_hides_prices(draft)


def _types_prices(draft) -> bool:
    from app.services.commercial import draft_types_prices

    return draft_types_prices(draft)


def labor_lines(draft) -> list[QuoteLineView]:
    """One line per milestone; none when the draft hides its prices, so no labor line ever shows $0 for a hidden price."""
    model = draft.pricing_model if draft is not None else None
    if model is None or _hides_prices(draft):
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


def _bound_schedule(draft):
    """The draft's EngagementSchedule, or None when the draft is unbound (no schedule, or one still a plain dict)."""
    schedule = (draft.engagement or {}).get("schedule") if draft is not None else None
    return schedule if hasattr(schedule, "invoices") else None


def _advance_percent(proposal, draft) -> Decimal:
    schedule = _bound_schedule(draft)
    terms: PaymentTerms | None = schedule.terms if schedule is not None else None
    if terms is None and draft is not None and draft.pricing_model is not None:
        terms = draft.pricing_model.payment_terms
    if terms is None and proposal.payment_terms:
        terms = PaymentTerms.model_validate(proposal.payment_terms)
    return _dec(terms.advance_percent) if terms is not None else Decimal(0)


def _labor_deposit(draft) -> Decimal:
    """The total of the bound schedule's invoices due at signing, as the schedule itself states them (never recomputed).

    Model basis: the "Deposit" row, which engagement places at week 0 only for terms that invoice a project deposit.
    Engine basis: the first phase's advance row only. Invoices carry no phase reference, so the link is the label
    `from_offer_view` builds from the phase id (f"{phase.id} advance"); dates are not used, because a first milestone
    of one working day or less ends on the start date, which also dates its balance and the next advance there.
    Upwork escrow and Upwork hourly terms invoice no advance at signing, so the deposit is 0 there.
    """
    schedule = _bound_schedule(draft)
    if schedule is None or (schedule.terms is not None and schedule.terms.type in UPWORK_TYPES):
        return ZERO
    if schedule.basis == "engine":
        first = f"{schedule.phases[0].id} advance" if schedule.phases else None
        due = [i for i in schedule.invoices if i.label == first]
    else:
        due = [i for i in schedule.invoices if i.label == "Deposit"]
    return _cents(sum((_dec(i.amount) for i in due), ZERO))


def totals(proposal, draft) -> QuoteTotals:
    terms = effective_terms(proposal, draft)
    model = draft.pricing_model if draft is not None else None
    labor_total = _cents(_dec(model.total_budget)) if model is not None else ZERO
    stored = stored_lines(proposal, terms)
    counted = [v for v in stored if not v.optional and v.billing != "usage"]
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
        has_taxable=any(v.taxable for v in stored if not v.optional))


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


_BILLING_LABELS = {"one_time": "One time", "monthly": "Monthly", "quarterly": "Quarterly", "semiannual": "Every 6 months",
                   "annual": "Annual", "usage": "Monthly, on actual usage"}
_DEPOSIT_PERIOD_WORDS = {"month": "month", "quarter": "quarter", "half": "six months", "year": "year"}
_ITEM_DESCRIPTION_LIMIT = 120


def _money(value: Decimal) -> str:
    return f"${value:,.2f}"


def _number(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _cell(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("|", " ")).strip()


def _item_cell(view: QuoteLineView) -> str:
    name, description = _cell(view.name), _cell(view.description)
    return f"{name} — {description}" if description and len(description) <= _ITEM_DESCRIPTION_LIMIT else name


def _table(headers: list[str], aligns: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(aligns) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def _unit_price(view: QuoteLineView) -> str:
    return f"{_money(view.unit_price)} per {_cell(view.unit)}" if view.billing == "usage" else _money(view.unit_price)


def _quantity(view: QuoteLineView) -> str:
    return f"{_number(view.quantity)} {_cell(view.unit)}" if view.kind == "usage" else _number(view.quantity)


def _join_phrases(parts: list[str]) -> str:
    if len(parts) <= 2:
        return " and ".join(parts)
    return ", ".join(parts[:-1]) + ", and " + parts[-1]


def _term_sentence(terms: QuoteTerms, recurring: list[QuoteLineView]) -> str:
    months = {v.term_months for v in recurring}
    if len(months) == 1:
        initial = months.pop()
        run = f"Recurring services run for an initial term of {initial} months"
        renew = f"renew for successive {initial}-month terms"
    else:
        run = "Recurring services run for the initial term shown for each item"
        renew = "renew for successive terms of the same length"
    if terms.renewal == "renew":
        return f"{run} and then {renew} unless either party gives notice."
    if terms.renewal == "month_to_month":
        return f"{run} and then continue month to month until either party gives notice."
    return f"{run} and then end unless renewed in writing."


def _deposit_sentence(terms: QuoteTerms, t: QuoteTotals, one_time: list[QuoteLineView],
                      recurring: list[QuoteLineView]) -> str:
    parts = []
    if t.labor_deposit > 0:
        parts.append("the project deposit")
    percent = _number(t.advance_percent)
    one_time_part = terms.deposit_basis != "labor_only" and t.advance_percent > 0 and any(
        v.deposit_included and v.amount > 0 for v in one_time)
    if one_time_part:
        parts.append(f"{percent}% of products and one-time fees")
    recurring_part = any(v.deposit_included and v.amount > 0 for v in recurring)
    if recurring_part and terms.deposit_basis == "contract_value_percent" and t.advance_percent > 0:
        parts.append(f"{percent}% of the recurring contract value")
    elif recurring_part and terms.deposit_basis == "recurring_periods":
        parts.append(f"the first {_DEPOSIT_PERIOD_WORDS[terms.deposit_period]} of recurring services")
    return f"Due at signing covers {_join_phrases(parts)}." if parts else ""


def quote_markdown(proposal, draft) -> str:
    """The client-facing quote block (tables, summary, term and deposit sentences); empty when there are no lines.

    The draft must be the one the export path already bound (rule R10); nothing here loads or binds a draft.
    unit_cost is never read.
    """
    if proposal is None or not has_quote(proposal):
        return ""
    terms = effective_terms(proposal, draft)
    t = totals(proposal, draft)
    views = stored_lines(proposal, terms)
    counted = [v for v in views if not v.optional]
    recurring = [v for v in counted if v.billing in MONTHS_PER_PERIOD]
    one_time = [v for v in counted if v.billing == "one_time"]
    usage = [v for v in counted if v.billing == "usage"]
    options = [v for v in views if v.optional]

    # Where the person types the prices the items are the price of the work, so the sentence would not be true.
    sections = [ITEMS_ONLY] if _hides_prices(draft) and not _types_prices(draft) else []
    if recurring:
        rows = [[_item_cell(v), _number(v.quantity), _money(v.unit_price), _BILLING_LABELS[v.billing],
                 f"{v.term_months} months", _money(v.amount)] for v in recurring]
        sections.append("**Recurring services**\n\n" + _table(
            ["Item", "Qty", "Unit price", "Billing", "Term", "Amount per period"],
            ["---", "---:", "---:", "---", "---", "---:"], rows))
    if one_time:
        rows = [[_item_cell(v), _number(v.quantity), _money(v.unit_price), _money(v.amount)] for v in one_time]
        sections.append("**Products and one-time fees**\n\n" + _table(
            ["Item", "Qty", "Unit price", "Amount"], ["---", "---:", "---:", "---:"], rows))
    if usage:
        rows = [[_item_cell(v), _quantity(v), _unit_price(v), _BILLING_LABELS["usage"]] for v in usage]
        sections.append("**Usage-based services**\n\n" + _table(
            ["Item", "Estimated qty", "Unit price", "Billing"], ["---", "---:", "---:", "---"], rows))
    if options:
        rows = [[_item_cell(v), _quantity(v), _unit_price(v), _BILLING_LABELS[v.billing]] for v in options]
        sections.append("**Options (not included in the amounts below)**\n\n" + _table(
            ["Item", "Qty", "Unit price", "Billing"], ["---", "---:", "---:", "---"], rows))

    summary = []
    if t.labor_total > 0:
        summary.append(["Services (hours-based, above)", _money(t.labor_total)])
    if t.one_time_lines > 0:
        summary.append(["Products and one-time fees", _money(t.one_time_lines)])
    if recurring:
        summary += [["Monthly recurring", _money(t.monthly_recurring)], ["Annual recurring", _money(t.annual_recurring)],
                    ["First-year amount", _money(t.first_year_total)],
                    [f"Contract value over {t.term_months} months", _money(t.contract_value)]]
    if t.due_at_signing > 0:
        summary.append(["Due at signing", _money(t.due_at_signing)])
    if _hides_prices(draft):
        # Beside a price that is not shown, a total of $0.00 reads as free work; a free item keeps its own row.
        summary = [row for row in summary if row[1] != _money(ZERO)]
    if summary:
        sections.append(_table(["Quote Summary", "Amount"], ["---", "---:"], summary))

    sentences = []
    if recurring:
        sentences.append(_term_sentence(terms, recurring))
    if t.due_at_signing > 0:
        sentences.append(_deposit_sentence(terms, t, one_time, recurring))
    sentence = " ".join(s for s in sentences if s)
    if sentence:
        sections.append(sentence)
    if t.has_taxable:
        sections.append("Amounts exclude applicable sales tax.")
    return "\n\n".join(sections)


def _fixed(value: Decimal, places: int) -> str:
    return format(value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP), "f")


def _frozen_line(view: QuoteLineView) -> dict:
    """One line as frozen: money as two-place strings, the quantity as a four-place string, no row id, no unit_cost."""
    return {
        "kind": view.kind, "name": view.name, "description": view.description, "unit": view.unit,
        "billing": view.billing, "quantity": _fixed(view.quantity, 4), "unit_price": _fixed(view.unit_price, 2),
        "amount": _fixed(view.amount, 2), "term_months": view.term_months, "periods": view.periods,
        "contract_value": _fixed(view.contract_value, 2), "taxable": view.taxable,
        "deposit_included": view.deposit_included, "optional": view.optional,
        "quantity_basis": view.quantity_basis, "scope_ref": view.scope_ref, "clin": view.clin,
    }


def _frozen_totals(t: QuoteTotals) -> dict:
    return {
        "labor_total": _fixed(t.labor_total, 2), "one_time_lines": _fixed(t.one_time_lines, 2),
        "one_time_total": _fixed(t.one_time_total, 2), "monthly_recurring": _fixed(t.monthly_recurring, 2),
        "annual_recurring": _fixed(t.annual_recurring, 2), "first_year_total": _fixed(t.first_year_total, 2),
        "contract_value": _fixed(t.contract_value, 2), "term_months": t.term_months,
        "labor_deposit": _fixed(t.labor_deposit, 2), "lines_deposit": _fixed(t.lines_deposit, 2),
        "due_at_signing": _fixed(t.due_at_signing, 2), "advance_percent": _fixed(t.advance_percent, 2),
        "has_taxable": t.has_taxable,
    }


def frozen_content(proposal, draft, draft_run_id) -> tuple[str, str]:
    """The canonical text of a quote version and its sha256 hex: labor lines then stored lines, the terms and the totals.

    `draft` must be bound (rule R10) or None. Canonical JSON (sorted keys, no spaces); no row ids, so the same quote
    hashes the same whatever its rows' ids; unit_cost is never read. prices_hidden is written only when true, so every
    other quote keeps its hash.
    """
    terms = effective_terms(proposal, draft)
    # By position, not insertion order; ties fall back to created_at then id, so the order is total. With distinct
    # positions the row ids never decide the order, so the hash does not depend on them.
    order = {str(line.id): (line.position, line.created_at, str(line.id)) for line in proposal.quote_lines}
    stored = sorted(stored_lines(proposal, terms), key=lambda v: order[v.id])
    views = labor_lines(draft) + stored
    content = {
        "lines": [_frozen_line(v) for v in views],
        "terms": terms.model_dump(mode="json"),
        "totals": _frozen_totals(totals(proposal, draft)),
        "draft_run_id": str(draft_run_id) if draft_run_id is not None else None,
    }
    if _hides_prices(draft):
        content["prices_hidden"] = True
    text = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()
