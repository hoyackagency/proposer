"""Quote math: the labor projection, stored lines, totals and the due-at-signing amount.

Pure functions: no session, no I/O. Every renderer, check and frozen version computes from here. Money is Decimal,
rounded half-up to cents at each result (the rule of app/services/pricing/money.py, kept in Decimal here because that
helper returns a float). Milestone estimates and the pricing model's total_budget are used as stored, never recomputed.
"""
import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal

from app.schemas.offers import LineOffer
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
    offer: LineOffer | None = None  # a person gave it for free; never decided from a price of 0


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


def has_client_quote(proposal) -> bool:
    """Whether the files print the quote block: stored lines, or a discount on a price worked out from hours alone."""
    return has_quote(proposal) or (proposal.offer is not None and proposal.offer.discount is not None)


def has_offer(proposal) -> bool:
    return proposal.offer is not None or any(line.offer is not None for line in proposal.quote_lines)


# The writer's one line about an offer. No number, no name: what was granted is printed by the app alone.
WRITER_OFFER_RULE = ("The app prints an offer in Pricing. Do not mention, describe or repeat any discount, free item or "
                     "end date.")


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def writer_fact_lines(proposal) -> list[str]:
    """The writer's view of the stored lines: names, quantities, billing and scope. Never a price, cost or total."""
    offer = [WRITER_OFFER_RULE] if has_offer(proposal) else []
    if not has_quote(proposal):
        return offer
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
    return out + offer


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
    from app.services.engagement import rate_shown  # deferred: a top-level import would be circular

    rate = _cents(_dec(model.billing_rate)) if draft.engine_run_id or rate_shown(model) else None
    views = []
    for milestone in model.milestones:
        amount = _cents(_dec(milestone.estimate))
        at = rate if milestone.rate is None else _cents(_dec(milestone.rate))  # the line's own rate, where lines have one
        views.append(QuoteLineView(
            id=None, kind="labor", name=milestone.milestone, description="", unit="project" if at is None else "hour", billing="one_time",
            quantity=Decimal(1) if at is None else _dec(milestone.hours), unit_price=amount if at is None else at, amount=amount, term_months=None, periods=None,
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
            scope_ref=line.scope_ref, clin=line.clin, offer=line.offer))
    return views


def _bound_schedule(draft):
    """The draft's EngagementSchedule, or None when the draft is unbound (no schedule, or one still a plain dict)."""
    schedule = (draft.engagement or {}).get("schedule") if draft is not None else None
    return schedule if hasattr(schedule, "invoices") else None


def _payment_terms(proposal, draft) -> PaymentTerms | None:
    schedule = _bound_schedule(draft)
    terms: PaymentTerms | None = schedule.terms if schedule is not None else None
    if terms is None and draft is not None and draft.pricing_model is not None:
        terms = draft.pricing_model.payment_terms
    if terms is None and proposal.payment_terms:
        terms = PaymentTerms.model_validate(proposal.payment_terms)
    return terms


def _advance_percent(proposal, draft) -> Decimal:
    terms = _payment_terms(proposal, draft)
    return _dec(terms.advance_percent) if terms is not None else Decimal(0)


def discount_refusal(proposal, draft) -> tuple[str, str] | None:
    """(code, words) why a discount on the project cannot stand on this proposal, or None. While it cannot, nothing
    prints or counts it and a saved export is refused (offers.export_guard); it is kept, not dropped."""
    from app.services.commercial import is_marketplace  # deferred: a top-level import would be circular

    if proposal.proposal_template != "default":
        return "offer_invalid", "A government bid cannot carry a discount on the project."
    terms = _payment_terms(proposal, draft)
    if is_marketplace(proposal) or (terms is not None and terms.type in UPWORK_TYPES):
        return "offer_invalid", ("On Upwork the amounts are set in the contract there, so a discount on the project "
                                 "cannot be shown. Change the price instead.")
    if _hides_prices(draft) and not _types_prices(draft):  # typed prices are the items, and those are shown
        return "offer_not_showable", ("Prices are hidden on this proposal, so a discount on the project cannot be shown. "
                                      "Discount an item instead, or show prices.")
    return None


def discount_percent(proposal, draft) -> Decimal | None:
    """The percent off the project that counts and prints; None without one, or while it cannot be shown."""
    offer = proposal.offer
    if offer is None or offer.discount is None or discount_refusal(proposal, draft) is not None:
        return None
    return Decimal(offer.discount.value)


def is_free(view: QuoteLineView) -> bool:
    return view.offer is not None and view.offer.kind == "free"


def _counted(view: QuoteLineView) -> bool:
    return not view.optional and view.billing != "usage"


def less(amount: Decimal, percent: Decimal | None) -> Decimal:
    return amount if percent is None else _cents(amount * (100 - percent) / 100)


def _priced(views: list[QuoteLineView], *, offer: bool, percent: Decimal | None) -> list[QuoteLineView]:
    """The lines as one money column counts them. A free item whose normal price is not shown counts 0 in both columns,
    so subtracting them tells nothing; one whose price is shown is free only with the offer. The project's percent
    comes off one-time items with no offer of their own."""
    out = []
    for view in views:
        if is_free(view) and (offer or not view.offer.show_value):
            view = replace(view, amount=ZERO, contract_value=ZERO)
        elif offer and percent is not None and view.offer is None and view.billing == "one_time" and _counted(view):
            amount = less(view.amount, percent)
            view = replace(view, amount=amount, contract_value=amount)
        out.append(view)
    return out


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


def totals(proposal, draft, *, offer: bool = False) -> QuoteTotals:
    """The regular prices, or with offer=True the prices with the offer. Without an offer both are the same."""
    terms = effective_terms(proposal, draft)
    model = draft.pricing_model if draft is not None else None
    percent = discount_percent(proposal, draft) if offer else None
    labor_total = less(_cents(_dec(model.total_budget)) if model is not None else ZERO, percent)
    stored = _priced(stored_lines(proposal, terms), offer=offer, percent=percent)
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
    labor_deposit = less(_labor_deposit(draft), percent)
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


def _months(count: int) -> str:
    return f"{count} month{'' if count == 1 else 's'}"


def goes_on(terms: QuoteTerms, recurring: list[QuoteLineView]) -> bool:
    """Whether what recurs just goes on until somebody stops it: a month at a time, with no longer term behind it."""
    return terms.renewal == "month_to_month" and bool(recurring) and all(v.term_months == 1 for v in recurring)


def _monthly(recurring: list[QuoteLineView]) -> bool:
    return all(v.billing == "monthly" for v in recurring)


def _term_sentence(terms: QuoteTerms, recurring: list[QuoteLineView]) -> str:
    if goes_on(terms, recurring):
        return f"Recurring services run {'month to month ' if _monthly(recurring) else ''}until either party gives notice."
    months = {v.term_months for v in recurring}
    if len(months) == 1:
        initial = months.pop()
        run = f"Recurring services run for an initial term of {_months(initial)}"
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


SUMMARY_LABEL = "Quote Summary"
OFFER_HEADER = ["Offer", "Applies to", "You save"]
GLANCE_HEADER = ["What you get", "Price"]
FREE, INCLUDED, NOTHING_DUE = "Free", "Included", "Nothing due"
TOTAL_ROW = "Total price"  # the hours-based price and the one-time items together
ONCE_ROW = "Total paid once"  # the same, where other items recur
_PERIOD_PRICE = {"monthly": "a month", "quarterly": "a quarter", "semiannual": "every 6 months", "annual": "a year"}


@dataclass(frozen=True)
class QuoteSummary:
    """The money the client reads, as printed. The files, the app's Pricing page and the export check share it."""

    header: list[str]  # "Quote Summary", then one column, or two: with the offer and at the regular price
    rows: list[list[str]]
    offers: list[list[str]]  # the rows of the offer table (OFFER_HEADER); empty when it is not printed
    project_price: Decimal | None  # the project price with the discount; None without one


def _shown_side(proposal) -> str | None:
    """The one price that was agreed ("offer" or "regular"), or None while the client still has a choice."""
    acceptance = proposal.acceptance
    return acceptance.price if acceptance is not None else None


def _reads_free(view: QuoteLineView, side: str | None) -> bool:
    """Whether the client reads "Free" for this item: no longer once they accepted at the regular price and its value was shown."""
    return is_free(view) and not (side == "regular" and view.offer.show_value)


def day_text(day) -> str:
    return f"{day:%B %-d, %Y}"


def _offer_columns(proposal) -> list[str]:
    from app.services.commercial import printed_valid_until  # deferred: a top-level import would be circular

    ends = proposal.offer.ends_on if proposal.offer is not None else None
    if ends is None or ends == printed_valid_until(proposal):
        return ["With this offer", "Regular price"]
    return [f"Through {day_text(ends)}", f"After {day_text(ends)}"]


def _free_for(view: QuoteLineView, terms: QuoteTerms) -> str:
    """What a free recurring item costs after its first term."""
    run = "Free for the first month" if view.term_months == 1 else f"Free for the first {view.term_months} months"
    if terms.renewal in ("renew", "month_to_month"):
        return f"{run}, then {_money(view.amount)} {_PERIOD_PRICE[view.billing]}."
    return f"Free for {_months(view.term_months)}."


def project_saving(proposal, draft) -> Decimal:
    """What the percent takes off the hourly price and the one-time items it covers."""
    percent = discount_percent(proposal, draft)
    if percent is None:
        return ZERO
    regular, reduced = totals(proposal, draft), totals(proposal, draft, offer=True)
    free = sum((v.amount for v in stored_lines(proposal, effective_terms(proposal, draft))
                if _counted(v) and v.billing == "one_time" and is_free(v) and v.offer.show_value), ZERO)
    return regular.one_time_total - reduced.one_time_total - free


def _offer_rows(proposal, draft, terms: QuoteTerms, counted: list[QuoteLineView]) -> list[list[str]]:
    rows = []
    percent = discount_percent(proposal, draft)
    if percent is not None and (saving := project_saving(proposal, draft)) > 0:
        covered = ["services (hours-based)"] if totals(proposal, draft).labor_total > 0 else []
        if any(v.offer is None and v.billing == "one_time" for v in counted):
            covered.append("products and one-time fees")
        what, label = f"{_number(percent)}% off the project", proposal.offer.discount.label
        applies = _join_phrases(covered)
        rows.append([f"{_cell(label)}: {what}" if label else what, applies[:1].upper() + applies[1:],
                     _money(saving)])
    for view in counted:
        if is_free(view) and view.offer.show_value:
            name = _cell(view.name)
            applies = f"{name}. {_free_for(view, terms)}" if view.billing in MONTHS_PER_PERIOD else name
            rows.append([f"{_cell(view.offer.label)}: free item" if view.offer.label else "Free item", applies,
                         _money(view.contract_value)])
    return rows


def _summary_cells(t: QuoteTotals, counted: list[QuoteLineView]) -> dict[str, str]:
    """One money column. A row whose every item was given for free says so; an unmarked item at 0 keeps its $0.00."""
    one_time = [v for v in counted if v.billing == "one_time"]
    recurring = [v for v in counted if v.billing in MONTHS_PER_PERIOD]

    def cell(amount: Decimal, items: list[QuoteLineView]) -> str:
        return FREE if amount == 0 and items and all(is_free(v) for v in items) else _money(amount)

    everything = counted if t.labor_total == 0 else []
    return {"services": _money(t.labor_total), "one_time": cell(t.one_time_lines, one_time),
            "one_time_total": _money(t.one_time_total),
            "monthly": cell(t.monthly_recurring, recurring), "annual": cell(t.annual_recurring, recurring),
            "first_year": cell(t.first_year_total, everything), "contract": cell(t.contract_value, everything),
            "due": _money(t.due_at_signing) if t.due_at_signing > 0 else NOTHING_DUE}


def summary(proposal, draft) -> QuoteSummary:
    terms = effective_terms(proposal, draft)
    counted = [v for v in stored_lines(proposal, terms) if _counted(v)]
    regular = totals(proposal, draft)
    side = _shown_side(proposal)
    offers = _offer_rows(proposal, draft, terms, counted) if side != "regular" and has_offer(proposal) else []
    percent = discount_percent(proposal, draft) if side != "regular" else None
    if offers and side is None:
        columns, sides = _offer_columns(proposal), [totals(proposal, draft, offer=True), regular]
    else:
        columns, sides = ["Amount"], [totals(proposal, draft, offer=True) if side == "offer" else regular]
    cells = [_summary_cells(t, counted) for t in sides]

    wanted = []
    if regular.labor_total > 0:
        wanted.append(("services", "Services (hours-based, above)"))
    if regular.one_time_lines > 0:
        wanted.append(("one_time", "Products and one-time fees"))
    recurring = [v for v in counted if v.billing in MONTHS_PER_PERIOD]
    if regular.labor_total > 0 and regular.one_time_lines > 0:
        # The two rows above are one price to the client (17-36). What recurs is never a part of it.
        wanted.append(("one_time_total", ONCE_ROW if recurring else TOTAL_ROW))
    if recurring:
        wanted.append(("monthly", "Monthly recurring"))
        if not goes_on(terms, recurring):  # no term, so there is no sum over one either
            wanted += [("annual", "Annual recurring"), ("first_year", "First-year amount"),
                       ("contract", f"Contract value over {_months(regular.term_months)}")]
    if any(t.due_at_signing > 0 for t in sides):
        wanted.append(("due", "Due at signing"))
    rows = [[label, *(column[key] for column in cells)] for key, label in wanted]
    if _hides_prices(draft):
        # Beside a price that is not shown, a total of $0.00 reads as free work; a free item keeps its own row.
        rows = [row for row in rows if any(cell != _money(ZERO) for cell in row[1:])]
    return QuoteSummary(header=[SUMMARY_LABEL, *columns], rows=rows, offers=offers,
                        project_price=totals(proposal, draft, offer=True).labor_total if percent is not None else None)


def offer_dates(proposal) -> str:
    """The sentence on how long the offer holds, beside the proposal's own last day."""
    from datetime import timedelta

    from app.services.commercial import printed_valid_until  # deferred: a top-level import would be circular

    ends = proposal.offer.ends_on if proposal.offer is not None else None
    until = printed_valid_until(proposal)
    if ends is None:
        return "This offer is valid for as long as this proposal."
    if ends == until:
        return f"This offer and this proposal are valid until {day_text(ends)}."
    said = f"This offer applies if you accept this proposal on or before {day_text(ends)}."
    if until is None or until < ends:
        return f"{said} After that date, the regular prices apply."
    first = ends + timedelta(days=1)
    if first == until:
        return f"{said} On {day_text(until)}, the regular prices apply."
    since = f"{first:%B %-d}" if first.year == until.year else day_text(first)
    return f"{said} From {since} until {day_text(until)}, the regular prices apply."


def _offer_sentences(proposal, draft, printed: QuoteSummary, views: list[QuoteLineView]) -> list[str]:
    """What the offer table cannot say: how the client gets the discount, what it leaves out, and how long it holds."""
    out = []
    percent = discount_percent(proposal, draft)
    if percent is not None and printed.project_price is not None:
        model = draft.pricing_model if draft is not None else None
        if printed.project_price > 0:
            out.append(f"With this offer, each project invoice is reduced by {_number(percent)}%. "
                       "The milestone amounts above are before the offer."
                       + (" The amounts shown are based on the estimate above." if model.pricing_method == "t_and_m" else ""))
        left_out = [words for words, there in (
            ("recurring services", any(v.billing in MONTHS_PER_PERIOD and not v.optional for v in views)),
            ("usage-based services", any(v.billing == "usage" and not v.optional for v in views)),
            ("options", any(v.optional for v in views)), ("ongoing support", bool(proposal.support_annual_percent))) if there]
        if left_out:
            out.append(f"The discount does not cover {_join_phrases(left_out)}.")
        if model is not None and model.client_budget and printed.project_price > 0:
            within = printed.project_price <= _cents(_dec(model.client_budget))
            out.append(f"With this offer, the project price is {_money(printed.project_price)}, "
                       + ("within your stated budget." if within else "still above your stated budget."))
    if _shown_side(proposal) is None:
        out.append(offer_dates(proposal))
    return out


def accepted_sentence(proposal) -> str | None:
    acceptance = proposal.acceptance
    if acceptance is None or acceptance.price is None:
        return None
    return f"Accepted {day_text(acceptance.accepted_on)} at the {acceptance.price} price."


@dataclass(frozen=True)
class SaidPrice:
    """A price as a person says it, the same on every page and in every file: what is paid once, and what is paid again,
    how often and for how long. What recurs is never added to the rest without its months (17-47)."""

    once: Decimal
    again: tuple[tuple[Decimal, str], ...]  # (300.00, "a month")
    run: str  # " for 12 months", ", month to month", ", until either party gives notice"; empty where nothing recurs

    def amounts(self, money=_money) -> str:
        again = _join_phrases([f"{money(amount)} {period}" for amount, period in self.again])
        if not again:
            return money(self.once)
        return f"{money(self.once)} once and {again}" if self.once > 0 else again

    def words(self, money=_money) -> str:
        return self.amounts(money) + self.run


def said_price(proposal, draft, *, offer: bool = False) -> SaidPrice | None:
    """The price in words, or None while there is none: at the regular prices, or with offer=True with the offer."""
    terms = effective_terms(proposal, draft)
    priced = _priced(stored_lines(proposal, terms), offer=offer, percent=discount_percent(proposal, draft) if offer else None)
    recurring = [v for v in priced if v.billing in MONTHS_PER_PERIOD and _counted(v) and v.amount > 0]
    once = totals(proposal, draft, offer=offer).one_time_total
    if once <= 0 and not recurring:
        return None
    again = tuple((sum((v.amount for v in recurring if v.billing == billing), ZERO), period)
                  for billing, period in _PERIOD_PRICE.items() if any(v.billing == billing for v in recurring))
    months = sorted({v.term_months for v in recurring})
    run = ("" if not months else (", month to month" if _monthly(recurring) else ", until either party gives notice") if goes_on(terms, recurring)
           else f" for {_months(months[0])}" if len(months) == 1 else f" for {months[0]} to {_months(months[-1])}")
    return SaidPrice(once=once, again=again, run=run)


def price_words(proposal, draft, *, offer: bool = False) -> str | None:
    said = said_price(proposal, draft, offer=offer)
    return said.words() if said is not None else None


def terms_said(proposal, draft) -> bool:
    """Whether somebody ever said how long what recurs runs: on this proposal, in its brief, or for the whole workspace. If
    not, it has the terms that every workspace starts with, and those count until somebody does."""
    terms = effective_terms(proposal, draft)
    return proposal.quote_terms is not None or (terms.term_months, terms.renewal) != (QuoteTerms().term_months, QuoteTerms().renewal)


def terms_open(proposal, draft) -> bool:
    """Whether a price recurs and nobody ever said for how long."""
    recurs = any(line.billing in MONTHS_PER_PERIOD and line.term_months is None and not line.optional for line in proposal.quote_lines)
    return recurs and proposal.proposal_template == "default" and not terms_said(proposal, draft)


@dataclass(frozen=True)
class WholePrice:
    """The hours-based price and the added items together, at the regular price, for the at-a-glance page (17-36)."""

    label: str  # the tile's label
    said: SaidPrice
    amount: Decimal  # all of it, over the months it runs
    due_at_signing: Decimal | None  # set only where the items add to the deposit the payment schedule states
    before_offer: bool  # an offer in Pricing changes this amount


def whole_price(proposal, draft) -> WholePrice | None:
    """What the quote's totals add to the schedule's own price. None where the hours-based price is the whole price
    (no counted item with a price) or is not shown (hidden or typed prices)."""
    if proposal is None or not has_quote(proposal) or _hides_prices(draft):
        return None
    t = totals(proposal, draft)
    if t.labor_total <= 0 or t.contract_value == t.labor_total:
        return None
    said = said_price(proposal, draft)

    def amount(of: QuoteTotals) -> Decimal:
        return of.contract_value if said.again else of.one_time_total

    return WholePrice(
        label=f"Price,{said.run.removeprefix(',')}" if said.again else TOTAL_ROW, said=said, amount=amount(t),
        due_at_signing=t.due_at_signing if t.lines_deposit > 0 else None,
        before_offer=_shown_side(proposal) != "regular" and amount(totals(proposal, draft, offer=True)) != amount(t))


GLANCE_ITEMS = 12  # more would push the totals off the page
_PERIODS = {"monthly": " a month", "quarterly": " a quarter", "semiannual": " every 6 months", "annual": " a year"}


def glance(proposal, draft) -> str | None:
    """The at-a-glance page where a person typed the prices: what the client gets and its price, then the totals as Pricing
    prints them. None without a priced item. Options are not listed: the totals do not count them."""
    views = [v for v in stored_lines(proposal, effective_terms(proposal, draft)) if not v.optional] if has_quote(proposal) else []
    if not views:
        return None
    side = _shown_side(proposal)

    def price(v: QuoteLineView) -> str:
        if _reads_free(v, side):
            return FREE
        return _unit_price(v) if v.billing == "usage" else _money(v.amount) + _PERIODS.get(v.billing, "")

    parts = [_table(GLANCE_HEADER, ["---", "---:"], [[_item_cell(v), price(v)] for v in views[:GLANCE_ITEMS]])]
    if more := len(views) - GLANCE_ITEMS if len(views) > GLANCE_ITEMS else 0:
        parts.append(f"{more} more {'item is' if more == 1 else 'items are'} listed in Pricing.")
    printed = summary(proposal, draft)
    if printed.rows:
        parts.append(_table(printed.header, ["---", *["---:"] * (len(printed.header) - 1)], printed.rows))
    return "\n\n".join(parts)


def quote_markdown(proposal, draft) -> str:
    """The client-facing quote block (tables, summary, term and deposit sentences); empty when there are no lines and no
    discount.

    The draft must be the one the export path already bound (rule R10); nothing here loads or binds a draft.
    unit_cost is never read. An offer is printed here and nowhere else: the item tables keep the regular prices.
    """
    if proposal is None or not has_client_quote(proposal):
        return ""
    if not has_quote(proposal) and discount_percent(proposal, draft) is None:
        return ""  # the only thing to print is a discount that cannot be shown
    terms = effective_terms(proposal, draft)
    side = _shown_side(proposal)
    t = totals(proposal, draft, offer=side == "offer")
    views = stored_lines(proposal, terms)
    counted = [v for v in views if not v.optional]
    recurring = [v for v in counted if v.billing in MONTHS_PER_PERIOD]
    one_time = [v for v in counted if v.billing == "one_time"]
    usage = [v for v in counted if v.billing == "usage"]
    options = [v for v in views if v.optional]

    def price(v: QuoteLineView) -> str:
        return INCLUDED if is_free(v) and not v.offer.show_value else _money(v.unit_price)

    def amount(v: QuoteLineView) -> str:
        return FREE if _reads_free(v, side) else _money(v.amount)

    # Where the person types the prices the items are the price of the work, so the sentence would not be true.
    sections = [ITEMS_ONLY] if _hides_prices(draft) and not _types_prices(draft) else []
    if recurring:
        rows = [[_item_cell(v), _number(v.quantity), price(v), _BILLING_LABELS[v.billing],
                 ("Month to month" if _monthly([v]) else "Until notice") if goes_on(terms, [v]) else _months(v.term_months), amount(v)] for v in recurring]
        sections.append("**Recurring services**\n\n" + _table(
            ["Item", "Qty", "Unit price", "Billing", "Term", "Amount per period"],
            ["---", "---:", "---:", "---", "---", "---:"], rows))
    if one_time:
        rows = [[_item_cell(v), _number(v.quantity), price(v), amount(v)] for v in one_time]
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

    printed = summary(proposal, draft)
    if printed.offers:
        sections.append("**Your offer**\n\n" + _table(OFFER_HEADER, ["---", "---", "---:"], printed.offers))
        sections.append(" ".join(_offer_sentences(proposal, draft, printed, views)))
    if printed.rows:
        sections.append(_table(printed.header, ["---", *["---:"] * (len(printed.header) - 1)], printed.rows))
    if accepted := accepted_sentence(proposal):
        sections.append(accepted)

    sentences = []
    if recurring:
        sentences.append(_term_sentence(terms, recurring))
    if t.due_at_signing > 0:
        paid = _priced(counted, offer=side == "offer", percent=None)  # an item that costs nothing is no part of what is due
        sentences.append(_deposit_sentence(terms, t, [v for v in paid if v.billing == "one_time"],
                                           [v for v in paid if v.billing in MONTHS_PER_PERIOD]))
    sentence = " ".join(s for s in sentences if s)
    if sentence:
        sections.append(sentence)
    if t.has_taxable:
        sections.append("Amounts exclude applicable sales tax.")
    return "\n\n".join(section for section in sections if section)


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
        **({"offer": view.offer.model_dump(mode="json", include={"kind", "show_value", "label"})} if view.offer else {}),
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
    hashes the same whatever its rows' ids; unit_cost is never read. prices_hidden, the offer, the last valid day and how
    it was accepted are written only when used, so every other quote keeps its hash. Who granted an offer, and when, is
    never written here: it would make a new version of the same content.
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
        if _types_prices(draft):  # the items are the price and are shown, so a copy can say what was offered
            content["prices_typed"] = True
    if has_offer(proposal):
        offer = proposal.offer
        content["offer"] = offer.model_dump(mode="json", exclude={"granted_by", "granted_at"}) if offer is not None else {}
        content["offer_totals"] = _frozen_totals(totals(proposal, draft, offer=True))
    if has_offer(proposal) or proposal.validity_mode == "date":
        from app.services.commercial import printed_valid_until  # deferred: a top-level import would be circular

        until = printed_valid_until(proposal)
        content["validity"] = until.isoformat() if until is not None else None
    if proposal.acceptance is not None:
        content["acceptance"] = proposal.acceptance.model_dump(mode="json", include={"accepted_on", "price"})
    text = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()
