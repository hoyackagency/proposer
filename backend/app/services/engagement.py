"""The engagement schedule: phases and invoices built once, read by the glance page and the charts (WS12).

Pure: no database, no browser. Two bases feed the same shape: the writer's pricing model (weeks from kickoff, no
calendar dates) and the engine offer (real dates). Money is computed here and never recomputed downstream.
"""
from __future__ import annotations

import dataclasses
import math
import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, NamedTuple

from app.schemas.invoice_days import InvoiceDays
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import DateRange, PricingCostModel
from app.services.engine_pricing import OfferView
from app.services.engine_runs.calendar import end_date as calendar_end, working_weeks
from app.services.engine_pricing_render import MARKER_RE as CHART_MARKER_RE, target_state, team
from app.services.visuals import placement as visual_placement

WEEKS_PER_MONTH = 4.345


@dataclass(frozen=True)
class Phase:
    id: str
    label: str
    hours: float
    price: float
    begin: float
    end: float
    begin_date: date | None
    end_date: date | None


@dataclass(frozen=True)
class Invoice:
    label: str
    week: float
    date: date | None
    amount: float
    cumulative: float
    first_day: date | None = None  # the days the invoice is for, where the proposal has a choice of invoice days
    last_day: date | None = None


class Band(NamedTuple):
    start_week: float
    end_week: float
    label: str


@dataclass(frozen=True)
class EngagementSchedule:
    basis: Literal["engine", "model"]
    start_date: date | None
    total_hours: float
    total_price: float
    weekly_hours: float
    weekly_burn: float
    timeline_weeks: float
    phases: list[Phase]
    invoices: list[Invoice]
    terms: PaymentTerms | None
    target_date: date | None
    target_state: str | None = None
    billing_rate: float | None = None  # model basis: the blended rate Pricing's summary table prints
    team: str | None = None  # engine basis: the team and pace exactly as engine Pricing prints them
    phase_basis: Literal["planned", "derived"] = "derived"
    bands: tuple[Band, ...] = ()
    prices_hidden: bool = False  # the draft shows no price: every amount here is 0, there are no invoices, and nothing prints one
    invoice_rule: str | None = None  # when monthly invoices go out, in words; only where the proposal has that choice


def is_trivial_for_charts(schedule: EngagementSchedule) -> bool:
    return len(schedule.phases) < 2 or schedule.timeline_weeks < 2


def _cents(value: float) -> int:
    return round(value * 100)


def _finite_positive(value: float) -> bool:
    return math.isfinite(value) and value > 0


Row = tuple[str, float, date | None, int]  # label, week, date, amount in cents


def _close(raw: list[Row]) -> list[Invoice]:
    """Invoices from rows in cents: zero rows are dropped, so every amount is positive and the cumulative strictly rises."""
    invoices: list[Invoice] = []
    running = 0
    for label, week, when, amount in sorted(raw, key=lambda row: row[1]):
        if amount <= 0:
            continue
        running += amount
        invoices.append(Invoice(label, week, when, amount / 100, running / 100))
    return invoices


def _allocate(weights: list[float], total: int) -> list[int]:
    """Split total cents across weights proportionally; cumulative rounding keeps every part >= 0 and the sum exact."""
    whole = sum(weights)
    if not weights:
        return []
    if not _finite_positive(whole):
        weights, whole = [1.0] * len(weights), float(len(weights))
    parts, done, previous = [], 0.0, 0
    for weight in weights:
        done += weight
        current = total if len(parts) == len(weights) - 1 else round(total * done / whole)
        parts.append(current - previous)
        previous = current
    return parts


class MonthlyPaymentTermsError(ValueError):
    """Conflicting contractual monthly money must not trigger replacement pricing or fallback."""


def _monthly_total_rounds(amount: float, months: int, total: float) -> bool:
    # A fee rounded to cents can differ from the exact monthly share by at most half a cent.
    # Allocate those residual cents across invoices, without permitting a different contractual fee.
    return 2 * abs(_cents(amount) * months - _cents(total)) <= months


def validate_monthly_payment_terms(model: PricingCostModel, terms: PaymentTerms | None) -> None:
    """Resolved monthly terms must agree with model money and any explicit subscription term.

    Older models without fee/term fields still have an authoritative total. Half-cent rounding ties may use either
    adjacent cent for the quoted fee; invoice allocation preserves the exact total and differs by at most one cent.
    A model that hides its prices has no money to agree with; the proposal keeps its terms for when prices show again.
    """
    if terms is None or terms.type != "monthly_fee" or model.prices_hidden:
        return
    amount, months, total = terms.monthly_amount, terms.term_months, model.total_budget
    problems = []
    if model.term_months is not None and months != model.term_months:
        problems.append(f"term is {months} months, but the pricing model states {model.term_months} months")
    if model.monthly_fee is not None and _cents(amount) != _cents(model.monthly_fee):
        rounding_tie = (_monthly_total_rounds(amount, months, total)
                        and _monthly_total_rounds(model.monthly_fee, model.term_months or months, total))
        if not rounding_tie:
            problems.append(f"monthly fee is ${amount:,.2f}, but the pricing model states ${model.monthly_fee:,.2f}")
    if not _monthly_total_rounds(amount, months, total):
        problems.append(f"${amount:,.2f} × {months} months does not match the agreed total of ${total:,.2f}")
    if problems:
        raise MonthlyPaymentTermsError(
            "Monthly payment terms conflict with the pricing model: " + "; ".join(problems)
            + ". Update the requested or stored monthly fee and term to match the agreed pricing, or revise the pricing model before generating the proposal."
        )


def _cap(amounts: list[int], cap: int) -> list[int]:
    if sum(amounts) > len(amounts) * cap:
        raise ValueError(
            f"Monthly invoice ceiling of ${cap / 100:,.2f} cannot cover the remaining ${sum(amounts) / 100:,.2f} "
            f"across {len(amounts)} invoices before the plan finishes. Raise the ceiling or reduce the agreed scope and total."
        )
    out = [min(a, cap) for a in amounts]
    excess = sum(amounts) - sum(out)
    for i in range(len(out) - 1, -1, -1):
        take = min(cap - out[i], excess)
        out[i] += take
        excess -= take
    return out


def _model_invoices(terms: PaymentTerms, phases: list[Phase], total: int, weeks: float) -> list[Invoice]:
    deposit = _cents(total / 100 * terms.advance_percent / 100)
    allocated = _allocate([p.price for p in phases], total)
    raw: list[Row] = []
    if terms.type == "monthly_fee":
        parts = _allocate([1.0] * terms.term_months, total)
        raw.extend((f"Month {k}", WEEKS_PER_MONTH * (k - 1), None, part) for k, part in enumerate(parts, 1))
    elif terms.type == "upwork_hourly":  # Upwork bills the hours each week: no advance, the last row may be a part week
        bounds = [float(w) for w in range(1, math.ceil(weeks)) if w < weeks] + [weeks]
        lengths = [b - a for a, b in zip([0.0] + bounds, bounds)]
        raw.extend((f"Week {n}", week, None, amount) for n, (week, amount) in enumerate(zip(bounds, _allocate(lengths, total)), 1))
    elif terms.type == "upwork_escrow":
        for phase, price in zip(phases, allocated):
            advance = _cents(price / 100 * terms.advance_percent / 100)
            raw.append((f"{phase.id} advance", phase.begin, None, advance))
            raw.append((f"{phase.id} balance", phase.end, None, price - advance))
    else:
        raw.append(("Deposit", 0.0, None, deposit))
        if terms.type == "net":
            shares = _allocate([float(a) for a in allocated], deposit)
            for phase, price, share in zip(phases, allocated, shares):
                raw.append((f"{phase.id} acceptance", phase.end, None, price - share))
        elif terms.type == "substantial_completion":
            raw.append(("Substantial completion", weeks, None, total - deposit))
        else:  # Time accrued, with the deposit credited pro rata; the final row stays at the plan's finish.
            bounds = [WEEKS_PER_MONTH * m for m in range(1, math.ceil(weeks / WEEKS_PER_MONTH)) if WEEKS_PER_MONTH * m < weeks] + [weeks]
            lengths = [b - a for a, b in zip([0.0] + bounds, bounds)]
            accrued = _allocate(lengths, total)
            rows = [a - share for a, share in zip(accrued, _allocate([float(a) for a in accrued], deposit))]
            if terms.monthly_ceiling:
                rows = _cap(rows, _cents(terms.monthly_ceiling))
            labels = [f"Month {n}" for n in range(1, len(bounds))] + ["Final"]
            raw.extend((label, week, None, amount) for label, week, amount in zip(labels, bounds, rows))
    return _close(raw)


def planned_weeks_valid(model: PricingCostModel) -> bool:
    """Every milestone carries finite planned weeks with 0 <= start < end."""
    def ok(m) -> bool:
        if m.start_week is None or m.end_week is None:
            return False
        start, end = float(m.start_week), float(m.end_week)
        return math.isfinite(start) and math.isfinite(end) and 0 <= start < end
    return bool(model.milestones) and all(ok(m) for m in model.milestones)


def plan_weeks(model: PricingCostModel) -> float:
    """The weeks the schedule runs: to the last planned week, else the model's own timeline."""
    return max(float(m.end_week) for m in model.milestones) if planned_weeks_valid(model) else float(model.timeline_weeks)


def weeks_named(model: PricingCostModel) -> int:
    """The whole weeks the client is told."""
    weeks = plan_weeks(model)
    return max(1, math.ceil(weeks)) if math.isfinite(weeks) else 1


def plan_pace(model: PricingCostModel) -> float:
    """The weekly hours the plan really holds: its hours over the weeks it names, so the two multiply to its total.

    `recommended_weekly_hours` is the most the business works in a week. It places the weeks and sets limits (an Upwork
    contract's weekly limit), and is not the pace of a plan that runs longer than it needs to. A
    monthly fee keeps the pace it buys, unless the plan's weeks are not the ones that pace needs."""
    stored, hours, weeks = float(model.recommended_weekly_hours), float(model.total_hours), weeks_named(model)
    if not _finite_positive(stored) or not _finite_positive(hours) or plan_weeks(model) <= 0:
        return stored  # a model that names no pace, or no plan to work one out from
    if model.monthly_fee and model.term_months and 0 <= weeks - hours / stored <= 1:
        return stored
    return round(hours / weeks, 2)


def plan_burn(model: PricingCostModel) -> float:
    """What a week of the plan costs at `plan_pace`; 0 when prices are hidden."""
    if model.prices_hidden:
        return 0.0
    if plan_pace(model) == float(model.recommended_weekly_hours):
        return float(model.weekly_burn)
    return round(float(model.total_budget) / weeks_named(model), 2)


def as_stated(model: PricingCostModel) -> PricingCostModel:
    """The model as a writer or reviewer reads it: the pace is the plan's. Never saved; the stored pace is the limit."""
    return model.model_copy(update={"recommended_weekly_hours": plan_pace(model), "weekly_burn": plan_burn(model)})


def own_rates(model: PricingCostModel) -> bool:
    """Whether the lines have hourly rates of their own (a person set one on a line in the Prices table)."""
    return any(milestone.rate is not None for milestone in model.milestones)


def rate_shown(model: PricingCostModel, method: str | None = None) -> bool:
    """False for a fixed price that is not its hours at the rate, as in an estimate that AI makes faster, and where lines
    have rates of their own: a client who multiplies the two would find another price."""
    if own_rates(model):
        return False
    apart = abs(float(model.total_hours) * float(model.billing_rate) - float(model.total_budget))
    return (method or model.pricing_method) != "fixed_price" or apart <= max(1.0, 0.01 * float(model.total_budget))


def pace_rows(hours: float, burn: float) -> tuple[str, str]:
    """Pricing's two ways to print the pace: alone, and with its weekly cost."""
    return f"| Pace | {hours:g} hrs/week |", f"| Recommended weekly burn | {hours:g} hrs/week (${burn:,.0f}/week) |"


def weeks_text(weeks: float) -> str:
    """The length of a job as the client reads it everywhere: whole weeks, part of a week counted as one."""
    whole = max(1, math.ceil(weeks))
    return f"{whole} week{'' if whole == 1 else 's'}"


def with_plan_pace(pricing: str, model: PricingCostModel | None) -> str:
    """Stored Pricing text, or the letter, with the pace row and the monthly budget sentence an earlier version printed
    from the limit, without its invoice ceiling above the whole price and without a rate that does not make it. Only those exact words change; what somebody
    edited stays."""
    if model is None or not pricing:
        return pricing
    from app.services.identity import in_plain_words
    from app.services.proposal_writer_service import _money, with_plan_budget

    pricing = _words_under_price(with_plan_budget(pricing, model), model)
    old = pace_rows(model.recommended_weekly_hours, model.weekly_burn)
    new = pace_rows(plan_pace(model), plan_burn(model))
    swap = dict(zip(old, new))
    # An earlier version printed the rate beside a fixed price that is not its hours at that rate.
    rate = set() if rate_shown(model) else {f"| {label} | {_money(model.billing_rate)}/hr |" for label in ("Blended billing rate", "Hourly rate")}
    return "\n".join(in_plain_words(swap.get(line, line)) for line in pricing.split("\n") if line.strip() not in rate)


def blackout_week_bounds(start: date, window: DateRange) -> tuple[float, float]:
    """Inclusive client dates as half-open working-week offsets, shared by charts and validation.

    Work on the first blackout day is included, including a one-working-day window.
    Dates before kickoff clamp to zero through working_weeks; no plan-end clipping here.
    """
    return (float(working_weeks(start, window.start - timedelta(days=1))),
            float(working_weeks(start, window.end)))


def _bands(model: PricingCostModel, weeks: float) -> tuple[Band, ...]:
    """Client blackout windows in working weeks, clipped to the plan; none without a start date."""
    if model.start_date is None:
        return ()
    bands = []
    for window in model.blackouts:
        begin, end = blackout_week_bounds(model.start_date, window)
        end = min(end, weeks)
        if begin < end:
            bands.append(Band(begin, end, window.label))
    return tuple(bands)


def from_pricing_model(model: PricingCostModel, terms: PaymentTerms | None) -> EngagementSchedule | None:
    """The writer's schedule; None when degenerate (no page, no charts).

    Planned weeks on every milestone draw as given, overlaps kept, over max(end_week) weeks;
    otherwise the milestones run end to end over timeline_weeks. A model that hides its prices gives its hours and weeks
    only; a total of 0 without that choice is still degenerate.
    """
    validate_monthly_payment_terms(model, terms)
    planned, weeks = planned_weeks_valid(model), plan_weeks(model)
    hidden = model.prices_hidden
    total_hours, total_price = float(model.total_hours), 0.0 if hidden else _cents(float(model.total_budget)) / 100
    if not model.milestones or weeks < 1 or not (_finite_positive(total_hours) and (hidden or _finite_positive(total_price))):
        return None
    hours = [max(float(m.hours), 0.0) if math.isfinite(float(m.hours)) else 0.0 for m in model.milestones]
    weekly_hours = float(model.recommended_weekly_hours)
    phases = []
    if planned:
        for m, h in zip(model.milestones, hours):
            price = float(m.estimate) if math.isfinite(float(m.estimate)) and not hidden else 0.0
            phases.append(Phase(m.milestone, m.milestone, h, price, float(m.start_week), float(m.end_week), None, None))
    else:
        lengths = [h / weekly_hours for h in hours] if _finite_positive(weekly_hours) else list(hours)
        if not _finite_positive(sum(lengths)):
            lengths = [1.0] * len(hours)
        scale = weeks / sum(lengths)
        begin = 0.0
        for index, (m, h, length) in enumerate(zip(model.milestones, hours, lengths)):
            end = weeks if index == len(hours) - 1 else begin + length * scale
            price = float(m.estimate) if math.isfinite(float(m.estimate)) and not hidden else 0.0
            phases.append(Phase(m.milestone, m.milestone, h, price, begin, end, None, None))
            begin = end
    weekly_burn = plan_burn(model)
    invoices = _model_invoices(terms, phases, _cents(total_price), weeks) if terms and not hidden else []
    rate = 0.0 if hidden or not rate_shown(model) else float(model.billing_rate)
    return EngagementSchedule("model", None, total_hours, total_price, plan_pace(model), weekly_burn, weeks, phases, invoices, terms, None,
                              billing_rate=rate if _finite_positive(rate) else None,
                              phase_basis="planned" if planned else "derived", bands=_bands(model, weeks), prices_hidden=hidden)


def _month(start: date, months: int) -> tuple[int, int]:
    years, month = divmod(start.month - 1 + months, 12)
    return start.year + years, month + 1


def same_day_after(start: date, months: int) -> date:
    """The same day of a later month, or that month's last day."""
    year, month = _month(start, months)
    return date(year, month, min(start.day, monthrange(year, month)[1]))


def _months_after(start: date, months: int) -> date:
    """The same day of a later month, or that month's last day; a weekend moves to Monday."""
    day = same_day_after(start, months)
    return day + timedelta(days=7 - day.weekday() if day.weekday() > 4 else 0)


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    """The first to fourth, or with -1 the last, `weekday` (0 Monday) of a month."""
    if nth < 0:
        last = date(year, month, monthrange(year, month)[1])
        return last - timedelta(days=(last.weekday() - weekday) % 7)
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))


def invoice_days_between(start: date, end: date, days: InvoiceDays) -> list[date]:
    """The invoice days of the rule after `start` and before `end`, in order. The day is the one chosen, also on a weekend."""
    if days.rule == "repeat" and days.every != "month":
        step = timedelta(days={"week": 7, "2_weeks": 14, "4_weeks": 28}[days.every])
        day, out = start + timedelta(days=(days.weekday - start.weekday() - 1) % 7 + 1), []
        while day < end:
            out.append(day)
            day += step
        return out
    out = []
    for n in range((end.year - start.year) * 12 + end.month - start.month + 1):
        year, month = _month(start, n)
        if days.rule == "repeat":
            day = _nth_weekday(year, month, days.weekday, days.nth)
        else:  # the 1st, a chosen day, the last day (31), or without a number the day of the start date
            day = date(year, month, min(1 if days.rule == "first" else days.day or start.day, monthrange(year, month)[1]))
        if start < day < end:
            out.append(day)
    return out


def _working_days(first: date, last: date) -> int:
    """Monday to Friday, both days counted."""
    return sum((first + timedelta(days=n)).weekday() < 5 for n in range((last - first).days + 1))


def _month_days(year: int, month: int, working: bool) -> int:
    last = monthrange(year, month)[1]
    return _working_days(date(year, month, 1), date(year, month, last)) if working else last


def _months_in(first: date, last: date, working: bool = False) -> float:
    """The months from `first` through `last`: each day counts as one over the days of its month; by working days, each
    Monday to Friday as one over those of its month."""
    days = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return sum(1 / _month_days(day.year, day.month, working) for day in days if not working or day.weekday() < 5)


FeeRow = tuple[date, int, date, date]  # the invoice day, cents, the first and the last day it is for


def fee_rows(amount: int, total: int, start: date, months: int, days: InvoiceDays, period: int = 1) -> list[FeeRow]:
    """A fee of `amount` cents every `period` months, paid ahead over `months` months from `start` and adding up to
    `total`. The first invoice, at the start, is for the days up to the rule's first invoice day; every whole period
    after it is the full amount; the last one is for the days that are left, so the term costs its months to the cent.
    A repeat by weeks, which no month fits, shares the total by the days of each invoice. The days are calendar days, or
    with `days.fee_by` the working days of each month."""
    end = same_day_after(start, months)  # the first day after the term
    cuts = invoice_days_between(start, end, days)
    by_month = days.rule != "repeat" or days.every == "month"
    cuts = cuts[::period] if by_month else cuts
    firsts, lasts = [start] + cuts, [cut - timedelta(days=1) for cut in cuts] + [end - timedelta(days=1)]
    weights = [_months_in(first, last, days.fee_by == "working_days") for first, last in zip(firsts, lasts)]
    count, whole = len(firsts), months // period
    parts = _allocate(weights, total)
    if by_month and months % period == 0 and count in (whole, whole + 1) and count > 1:
        first = amount if count == whole else min(amount, round(amount * weights[0] / period))
        last = total - first - amount * (count - 2)
        if last >= 0:
            parts = [first] + [amount] * (count - 2) + [last]
    return list(zip(firsts, parts, firsts, lasts))


def _by_days(schedule: EngagementSchedule, start: date, end: date, days: InvoiceDays) -> list[Invoice] | None:
    """The invoices of a schedule with monthly invoices by the proposal's invoice days; None: it keeps its even months.

    Work by time: each invoice is the work up to the day before it, by the working days of that period (with
    `days.time_by` by its calendar days), and the last one,
    on the day the work ends, is the rest; the deposit is credited across them and a monthly ceiling still caps. A fixed
    monthly fee: `fee_rows`. A plan too short for a monthly invoice keeps its one final invoice, as its terms say."""
    terms, total = schedule.terms, _cents(schedule.total_price)
    if terms is None or not any(i.label.startswith("Month ") for i in schedule.invoices):
        return None
    name = "Month" if days.rule != "repeat" or days.every == "month" else "Invoice"
    covers: dict[str, tuple[date, date]] = {}
    raw: list[Row] = []
    if terms.type == "monthly_fee":
        for number, (when, part, first, last) in enumerate(fee_rows(_cents(terms.monthly_amount), total, start, terms.term_months, days), 1):
            raw.append((f"{name} {number}", (when - start).days / 7, when, part))
            covers[raw[-1][0]] = (first, last)
    elif terms.type == "deposit_monthly":
        cuts = invoice_days_between(start, end, days)
        firsts, lasts = [start] + cuts, [cut - timedelta(days=1) for cut in cuts] + [end]
        deposit = sum(_cents(i.amount) for i in schedule.invoices if i.label == "Deposit")
        count = (lambda first, last: (last - first).days + 1) if days.time_by == "calendar_days" else _working_days
        accrued = _allocate([float(count(first, last)) for first, last in zip(firsts, lasts)], total)
        amounts = [a - share for a, share in zip(accrued, _allocate([float(a) for a in accrued], deposit))]
        if terms.monthly_ceiling:
            try:
                amounts = _cap(amounts, _cents(terms.monthly_ceiling))
            except ValueError:  # the ceiling holds for even months only: the schedule keeps them
                return None
        raw.append(("Deposit", 0.0, start, deposit))
        for number, (cut, amount) in enumerate(zip(cuts, amounts), 1):
            raw.append((f"{name} {number}", (cut - start).days / 7, cut, amount))
        raw.append(("Final", schedule.timeline_weeks, end, amounts[-1]))
        covers = {label: period for (label, *_), period in zip(raw[1:], zip(firsts, lasts))}
    else:
        return None
    return [dataclasses.replace(i, first_day=covers[i.label][0], last_day=covers[i.label][1]) if i.label in covers else i
            for i in _close(raw)]


def dated(schedule: EngagementSchedule, start: date, days: InvoiceDays | None = None) -> EngagementSchedule:
    """The writer's schedule from the day a person typed: each week becomes the working day it falls on. `days` is the
    proposal's choice of when monthly invoices go out: each invoice is then the work or the fee of its own days
    (`_by_days`). Without one (a proposal from before the choice) a monthly invoice falls on the same day of each month
    and keeps its even months."""
    def day_of(week: float) -> date:
        return calendar_end(start, Decimal(str(round(week, 6)))) if week > 0 else start

    def invoiced(invoice: Invoice) -> date:
        if not invoice.label.startswith("Month "):
            return day_of(invoice.week)
        number = int(invoice.label.removeprefix("Month "))
        if schedule.terms is not None and schedule.terms.type == "monthly_fee":  # at the start of each month
            return _months_after(start, number - 1)
        return min(_months_after(start, number), day_of(schedule.timeline_weeks))  # never after the final invoice

    by_days = _by_days(schedule, start, day_of(schedule.timeline_weeks), days) if days is not None else None
    return dataclasses.replace(
        schedule, start_date=start,
        phases=[dataclasses.replace(p, begin_date=day_of(p.begin), end_date=day_of(p.end)) for p in schedule.phases],
        invoices=by_days if by_days is not None else [dataclasses.replace(i, date=invoiced(i)) for i in schedule.invoices])


def with_invoice_rule(schedule: EngagementSchedule, days: InvoiceDays | None) -> EngagementSchedule:
    """The schedule with the proposal's invoice rule in words, for a page that prints months and no dates, or the part
    months of a fixed fee (`_compose`). Before `dated`: a repeat by weeks no longer names its invoices by the month."""
    monthly = schedule.terms is not None and schedule.terms.type in ("deposit_monthly", "monthly_fee") \
        and any(i.label.startswith("Month ") for i in schedule.invoices)
    if days is None or not monthly:
        return schedule
    return dataclasses.replace(schedule, invoice_rule=days.words(fee=schedule.terms.type == "monthly_fee"))


def next_invoice_words(invoice: Invoice) -> str:
    """"March 1: $5,824.00 for February 10 to 28", for the Price step."""
    def named(day: date, month: bool = True) -> str:
        return f"{day:%B} {day.day}" if month else str(day.day)

    words = f"{named(invoice.date)}: ${invoice.amount:,.2f}"
    if invoice.first_day is None or invoice.last_day is None:
        return words + (" at the start" if invoice.label == "Deposit" else "")
    first, last = invoice.first_day, invoice.last_day
    if first == last:
        return f"{words} for {named(first)}"
    year = f", {last.year}" if first.year != last.year else ""
    return f"{words} for {named(first)} to {named(last, month=(first.year, first.month) != (last.year, last.month))}{year}"


_TIMELINE_ROW = re.compile(r"^\| Estimated timeline \|.*$", re.M)
_ASSUMED_START_ROW = re.compile(r"^\| Assumed start \|.*\n?", re.M)
_FASTER_ROW = re.compile(r"^\| Faster option \|.*\n?", re.M)


def with_dates(pricing: str, schedule: EngagementSchedule, written_for: date | None = None) -> str:
    """The writer's Pricing with the typed start date and the day the work should end, under its timeline row. A faster
    option worked out from another start (`written_for`) is left out: its date is no longer true."""
    from app.services.engine_pricing_render import day

    if schedule.basis != "model" or schedule.start_date is None or not schedule.phases:
        return pricing
    if written_for != schedule.start_date:
        pricing = _FASTER_ROW.sub("", pricing)
    rows = (f"| Start | {day(schedule.start_date.isoformat())} |\n"
            f"| Estimated completion | {day(max(p.end_date for p in schedule.phases).isoformat())} |")
    return _TIMELINE_ROW.sub(lambda found: f"{found[0]}\n{rows}", _ASSUMED_START_ROW.sub("", pricing), count=1)


def _weeks_between(start: date, when: date) -> float:
    return (when - start).days / 7


def from_offer_view(view: OfferView, terms: PaymentTerms | None) -> EngagementSchedule | None:
    """The schedule from the engine offer: real dates; each advance falls at its milestone's start, each balance at its end."""
    try:
        start = date.fromisoformat(view.start_date)
        ends = {d["id"]: date.fromisoformat(d["end_date"]) for d in view.milestone_dates}
        fee = float(view.row["fee"])
        total_hours = float(view.hours[f"P{view.priced_percentile}"])
        amounts = view.row.get("milestone_amounts") or {}
        by_id = {i["milestone"]: i for i in view.row.get("invoices") or []}
        if not view.milestones or not (_finite_positive(fee) and _finite_positive(total_hours)):
            return None
        phases, raw, begin_date = [], [], start
        for m in view.milestones:
            mid, end_date = m["id"], ends[m["id"]]
            row = by_id[mid]  # a priced milestone without an invoice entry is degenerate (KeyError)
            advance, balance = float(row["advance"]), float(row["balance"])
            price = float(amounts[mid]) if mid in amounts else advance + balance
            phases.append(Phase(mid, mid, float(m["hours"]), price, _weeks_between(start, begin_date),
                                _weeks_between(start, end_date), begin_date, end_date))
            raw.append((f"{mid} advance", _weeks_between(start, begin_date), begin_date, _cents(advance)))
            raw.append((f"{mid} balance", _weeks_between(start, end_date), end_date, _cents(balance)))
            begin_date = end_date
        weeks = _weeks_between(start, date.fromisoformat(view.row["end_date"]))
        target = date.fromisoformat(view.target_date) if view.target_date else None
        team_text = team(view.row["resources"], view.row["pace"])
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return None
    if weeks <= 0:
        return None
    fee_cents = _cents(fee)
    positive = [i for i, r in enumerate(raw) if r[3] > 0]
    if not positive:
        return None
    last = positive[-1]  # rounding drift between the rows and the fee lands on the last positive row
    label, week, when, amount = raw[last]
    raw[last] = (label, week, when, amount + fee_cents - sum(r[3] for r in raw))
    if raw[last][3] <= 0:
        return None
    fee = fee_cents / 100
    if view.weeks_only:  # nobody gave a start date: weeks print, by the milestones' own names
        titles = {m["id"]: m.get("label") or (m["titles"][0] if m.get("titles") else m["id"]) for m in view.milestones}
        phases = [dataclasses.replace(p, label=titles[p.id], begin_date=None, end_date=None) for p in phases]
        start, raw = None, [(label, week, None, amount) for label, week, _, amount in raw]
    return EngagementSchedule("engine", start, total_hours, fee, total_hours / weeks, fee / weeks, weeks, phases,
                              _close(raw), terms, target, target_state(view), team=team_text)


_TERMS_PARAGRAPH = re.compile(r"Payment terms:.*?(?=\n\n|\Z)", re.S)
_UPWORK_ADVANCE = re.compile(r"For each milestone, (\d+(?:\.\d+)?)% of the milestone price is paid through Upwork")
_ESCROW_ONLY = re.compile(r"100% of each milestone price is funded in (?:Upwork )?escrow")
_ESCROW_ADVANCE = re.compile(r"invoice (\d+(?:\.\d+)?)% of each milestone price as an advance")
_DEPOSIT = re.compile(r"invoice (\d+(?:\.\d+)?)% of the approved project budget up front as a project deposit")
_DAYS_AFTER = re.compile(r"payment due (\d+) days after")
_DUE_WITHIN = re.compile(r"[Ii]nvoices are due within (\d+) days")
_AT_MONTH_START = " at the start of each month"  # left out where the invoices repeat by weeks (`fee_words_for_days`)
_MONTHLY_FEE = re.compile(rf"invoice a flat monthly fee of \$([\d,]+(?:\.\d+)?)(?:{_AT_MONTH_START})? for (\d+) months?")
_CEILING = re.compile(r" ?(?:Monthly invoices|The final invoice) will not exceed \$(\d[\d,]*(?:\.\d+)?)\.")
_REVIEW = re.compile(r"(\d+) business days to review")
_UPWORK_HOURLY = re.compile(r"bills? the hours worked each week through an Upwork hourly contract(?:, with a weekly limit of (\d+) hours)?")


MONTHLY_WORDS = "invoice monthly based on time accrued"
ONE_INVOICE_WORDS = "send one final invoice when the work ends, based on time accrued"


def _limits_nothing(ceiling: float, model: PricingCostModel) -> bool:
    """A ceiling at or above the whole price limits nothing, and names an amount the client never pays."""
    return 0 < model.total_budget <= ceiling


def terms_under_price(terms: PaymentTerms | None, model: PricingCostModel | None) -> PaymentTerms | None:
    if terms is None or model is None or not terms.monthly_ceiling or not _limits_nothing(terms.monthly_ceiling, model):
        return terms
    return terms.model_copy(update={"monthly_ceiling": None})


def _words_under_price(text: str, model: PricingCostModel) -> str:
    return _CEILING.sub(lambda m: "" if _limits_nothing(float(m[1].replace(",", "")), model) else m[0], text)


def terms_words_for_plan(text: str, model: PricingCostModel) -> str:
    """The terms sentence as this plan's schedule bills it: a plan of a month or less has no monthly invoice
    (_model_invoices gives the deposit and one final row), so its words promise none. A ceiling is named only below the
    whole price. Any other terms stay as they are."""
    text = _words_under_price(text, model)
    if MONTHLY_WORDS not in text or not 0 < plan_weeks(model) <= WEEKS_PER_MONTH:  # 0: a model that names no length
        return text
    return (text.replace(MONTHLY_WORDS, ONE_INVOICE_WORDS)
            .replace("Monthly invoices will not exceed", "The final invoice will not exceed"))


def fee_words_for_days(pricing: str, terms: PaymentTerms | None, days: InvoiceDays | None) -> str:
    """Pricing's sentence of a fixed monthly fee where the proposal's invoices repeat by weeks: none of them falls "at
    the start of each month", so the words promise none, and the line under the payment table says when they go out. The
    amount and the months stay, and the sentence still reads as the same terms. Any other choice keeps its words."""
    if terms is None or terms.type != "monthly_fee" or days is None or days.rule != "repeat" or days.every == "month":
        return pricing
    return _MONTHLY_FEE.sub(lambda found: found[0].replace(_AT_MONTH_START, ""), pricing)


def pricing_terms_paragraph(text: str) -> str | None:
    """The last "Payment terms: ..." paragraph of a Pricing section, verbatim; None when there is none."""
    matches = _TERMS_PARAGRAPH.findall(text or "")
    return matches[-1].strip() if matches else None


# The payment sentences the writer printed from literals before they became settings (Unified Settings step 5): the
# hourly sentence and the subscription sentence before pricing.
# Frozen verbatim and read by nothing in the app: the parser's tests prove that drafts written with them still read.
LEGACY_TERMS_SENTENCES: tuple[str, ...] = (
    "Payment terms: Hoyack will invoice 20% of the approved project budget up front as a project deposit. "
    "After kickoff, Hoyack will invoice monthly based on time accrued.",
    "Payment terms: Hoyack will invoice a flat monthly fee (amount set by the pricing model) at the start "
    "of each month; invoices are due within 15 days.",
)


def terms_from_pricing_text(text: str) -> PaymentTerms | None:
    """The terms Proposer itself wrote into a Pricing section, read back from its own template sentences.

    Only the vocabulary of `_structured_payment_terms` (the hourly sentence the settings generate included, in both of its
    wordings, `terms_words_for_plan`), `_escrow_text`,
    `LEGACY_TERMS_SENTENCES` and the free-text parser's templates is recognised; a reworded or hand-written sentence
    gives None (no terms, no payment table)."""
    sentence = pricing_terms_paragraph(text)
    if sentence is None:
        return None
    review = _REVIEW.search(sentence)
    review_days = int(review.group(1)) if review else None
    deposit = _DEPOSIT.search(sentence)
    advance = float(deposit.group(1)) if deposit else 0.0
    kind, net_days = None, None
    if match := _MONTHLY_FEE.search(sentence):
        due = _DUE_WITHIN.search(sentence)
        try:
            return PaymentTerms(type="monthly_fee", advance_percent=0, review_days=review_days,
                                net_days=int(due.group(1)) if due else None,
                                monthly_amount=float(match.group(1).replace(",", "")), term_months=int(match.group(2)))
        except ValueError:
            return None
    if match := _UPWORK_HOURLY.search(sentence):
        return PaymentTerms(type="upwork_hourly", review_days=review_days,
                            weekly_hours_limit=int(match.group(1)) if match.group(1) else None)
    if match := _UPWORK_ADVANCE.search(sentence) or _ESCROW_ADVANCE.search(sentence):
        kind, advance = "upwork_escrow", float(match.group(1))
    elif _ESCROW_ONLY.search(sentence):
        kind, advance = "upwork_escrow", 0.0
    elif "upon substantial completion" in sentence:
        kind = "substantial_completion"
    elif "on acceptance of each milestone" in sentence:
        kind = "net"
    elif MONTHLY_WORDS in sentence or ONE_INVOICE_WORDS in sentence:
        kind = "deposit_monthly"
        due = _DUE_WITHIN.search(sentence)
        net_days = int(due.group(1)) if due else None
    if kind is None:
        return None
    if kind in ("substantial_completion", "net"):
        days = _DAYS_AFTER.search(sentence)
        if days is None:
            return None
        net_days = int(days.group(1))
    try:
        ceiling = _CEILING.search(sentence) if kind == "deposit_monthly" else None
        return PaymentTerms(type=kind, advance_percent=advance, review_days=review_days, net_days=net_days,
                            monthly_ceiling=float(ceiling.group(1).replace(",", "")) if ceiling else None)
    except ValueError:
        return None


def resolve_schedule_terms_and_caption(proposal, profile, draft) -> tuple[PaymentTerms | None, str | None]:
    """The schedule's terms and, when they were read from the draft's Pricing text, that "Payment terms: ..." paragraph
    verbatim for binding the invoice table. Stored, model or default terms give no caption."""
    from app.services.export_check.facts import resolve_terms

    terms = resolve_terms(proposal, profile, draft)
    if terms is not None:
        return terms, None
    pricing = getattr(draft, "pricing", "") or ""
    terms = terms_from_pricing_text(pricing)
    return (terms, pricing_terms_paragraph(pricing)) if terms is not None else (None, None)


def resolve_schedule_terms(proposal, profile, draft) -> PaymentTerms | None:
    """Stored, model or default terms (with the Upwork-safe override), else the terms the draft's own Pricing text states, else None."""
    return resolve_schedule_terms_and_caption(proposal, profile, draft)[0]


# --- The "Engagement at a Glance" page (WS12): a budgeted, one-page layout --------------------------------------------

GLANCE_HEADING = "Engagement at a Glance"
OUT_OF_SCOPE_POINTER = "See Scope Limitations (Phase 1)."
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


# Frozen 2026-10-22 (WS13): this decides Markdown; the renderer's own estimate in document_service is recalibrated
# independently. These are the weights document_service._estimate_print_units used when the glance ladder was tuned.
GLANCE_TRIM_CAPACITY = 3300
_TRIM_HEADING_UNITS = 240
_TRIM_TABLE_ROW = 150
_TRIM_LIST_ROW = 70
_TRIM_CHART = 1100


def _trim_plain_text(value: str) -> str:
    text = re.sub(r"\|.*\|", " ", value)
    text = re.sub(r"[*_#`>\-]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def glance_units(body: str) -> int:
    """The frozen print-unit estimate the trim ladder compares with GLANCE_TRIM_CAPACITY."""
    lines = body.splitlines()
    table_rows = sum(1 for line in lines if line.strip().startswith("|") and line.strip().endswith("|"))
    list_rows = sum(1 for line in lines if re.match(r"^\s*[-*]\s+", line))
    chart_rows = sum(1 for line in lines if CHART_MARKER_RE.match(line.strip()))
    return (_TRIM_HEADING_UNITS + len(_trim_plain_text(body)) + table_rows * _TRIM_TABLE_ROW + list_rows * _TRIM_LIST_ROW
            + chart_rows * _TRIM_CHART + visual_placement.marker_units(body))


def _fits(body: str) -> bool:
    return glance_units(body) <= GLANCE_TRIM_CAPACITY


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit)
    return text[:cut if cut > 0 else limit - 1].rstrip() + "…"


def _cell_text(text: str) -> str:
    return text.replace("|", "/")


def _first_sentence(text: str) -> str:
    text = " ".join(str(text or "").split())
    return _SENTENCE_END.split(text, maxsplit=1)[0] if text else ""


def _number(value: float) -> str:
    return f"{round(value):,}"


def pricing_hours(schedule: EngagementSchedule, value: float) -> str:
    """Hours as the basis' own Pricing table prints them."""
    from app.services.engine_pricing_render import hours

    return hours(value) if schedule.basis == "engine" else f"{value:g}"


def _whole_money(value: float) -> str:
    return f"${value:,.0f}"


def _price(schedule: EngagementSchedule, value: float) -> str:
    """Milestone and total prices as Pricing prints them: cents on the engine basis, whole dollars on the model basis."""
    from app.services.engine_pricing_render import money

    return money(value) if schedule.basis == "engine" else _whole_money(value)


def _invoice_money(schedule: EngagementSchedule, value: float) -> str:
    """Invoice amounts: cents on the engine basis; on the model basis whole dollars when whole, cents otherwise."""
    from app.services.engine_pricing_render import money

    if schedule.basis == "engine" or _cents(value) % 100:
        return money(value)
    return _whole_money(value)


def weeks_shown(schedule: EngagementSchedule) -> int:
    """The weeks as the basis' own Pricing table counts them: part of a week is a week on the model basis."""
    weeks = schedule.timeline_weeks
    return max(math.ceil(weeks) if schedule.basis == "model" or schedule.start_date is None else round(weeks), 1)


def _summary(schedule: EngagementSchedule) -> str:
    from app.services.engine_pricing_render import day

    count = len(schedule.phases)
    noun = "milestone" if count == 1 else "milestones"
    # The weekly figure prints only on the model basis, where Pricing states it; engine Pricing states the team's pace.
    weekly = (f" at roughly {pricing_hours(schedule, schedule.weekly_hours)} hours a week"
              if schedule.basis == "model" and _finite_positive(schedule.weekly_hours) else "")
    price = "" if schedule.prices_hidden else f", for {_price(schedule, schedule.total_price)}"
    line = (f"{count} {noun}, about {pricing_hours(schedule, schedule.total_hours)} hours over {weeks_text(weeks_shown(schedule))}"
            f"{weekly}{price}.")
    if schedule.phases and schedule.phases[-1].end_date:
        line += f" Estimated completion {day(max(p.end_date for p in schedule.phases).isoformat())}"
        if schedule.target_date and schedule.target_state:
            line += f"; the target date {day(schedule.target_date.isoformat())} is {schedule.target_state}"
        line += "."
    return line


def _whole_sentence(schedule: EngagementSchedule, whole, payments: bool) -> str:
    """What the items a person added in Pricing make of the price: the quote's own total, and what is due at signing
    where the items add to the deposit. The milestone and payment tables stay the schedule's, and say so."""
    def money(value) -> str:
        return _invoice_money(schedule, float(value))

    line = f"With the items listed in Pricing, the {'price' if whole.said.again else 'total price'} is {whole.said.words(money)}"
    if whole.said.run.startswith(" for"):
        line += f", {money(whole.amount)} in all"
    if whole.due_at_signing is not None:
        line += f", and {_invoice_money(schedule, float(whole.due_at_signing))} is due at signing"
    return line + (". The payments below are for the milestones only." if payments else ".")


def glance_tiles(schedule: EngagementSchedule, whole=None) -> list[tuple[str, str]]:
    """The (label, value) tiles the print renderer shows above the glance summary. Rendering only: the Markdown never
    carries them. Values come from the helpers the summary sentence uses, so the formats match; a tile with no value is
    dropped. Engine basis: price, duration, team, estimated completion. Model basis: price (none when the draft hides
    it), duration, pace, milestones. `whole` (quote.WholePrice) is the price where a person added items in Pricing."""
    from app.services.engine_pricing_render import day

    price = (("Total price", _price(schedule, schedule.total_price)) if whole is None
             else (whole.label, whole.said.amounts(lambda value: _invoice_money(schedule, float(value)))))
    tiles: list[tuple[str, str]] = [] if schedule.prices_hidden else [price]
    tiles.append(("Duration", weeks_text(weeks_shown(schedule))))
    if schedule.basis == "engine":
        if schedule.team:
            tiles.append(("Team", schedule.team))
        if schedule.phases and schedule.phases[-1].end_date:
            tiles.append(("Estimated completion", day(schedule.phases[-1].end_date.isoformat())))
    else:
        if _finite_positive(schedule.weekly_hours):
            tiles.append(("Pace", f"{schedule.weekly_hours:g} hrs/week"))
        done = max((p.end_date for p in schedule.phases if p.end_date), default=None)
        tiles.append(("Milestones", str(len(schedule.phases))) if done is None else ("Estimated completion", day(done.isoformat())))
    return tiles


def _phase_scope(schedule: EngagementSchedule, draft) -> dict[str, str]:
    model = getattr(draft, "pricing_model", None)
    by_name = {m.milestone: m.scope for m in model.milestones} if model else {}
    edited = getattr(draft, "milestone_scope", None) or {}
    return {p.id: by_name.get(p.id) or edited.get(p.id) or "" for p in schedule.phases}


def _scope_table(schedule: EngagementSchedule, draft, cell_limit: int) -> str:
    scopes = _phase_scope(schedule, draft)
    hidden = schedule.prices_hidden
    rows = (["| Milestone | What it delivers | Hours |", "| --- | --- | ---: |"] if hidden else
            ["| Milestone | What it delivers | Hours | Price |", "| --- | --- | ---: | ---: |"])
    for p in schedule.phases:
        delivers = _clip(_first_sentence(scopes[p.id]), cell_limit)
        price = "" if hidden else f" {_price(schedule, p.price)} |"
        rows.append(f"| {_cell_text(p.label)} | {_cell_text(delivers)} | {pricing_hours(schedule, p.hours)} |{price}")
    return "\n".join(rows)


def _when(schedule: EngagementSchedule, invoice: Invoice) -> str:
    from app.services.engine_pricing_render import day

    if invoice.date:
        return day(invoice.date.isoformat())
    if schedule.basis == "engine" and invoice.week > 0:
        return f"Week {math.ceil(invoice.week - 1e-9)}"  # as Pricing's key dates count them
    if invoice.label.startswith(("Month ", "Week ")):
        return invoice.label
    return "Kickoff" if invoice.week <= 0 else f"Week {max(math.floor(invoice.week + 0.5), 1)}"  # half-up, not banker's


def _invoice_label(invoice: Invoice) -> str:
    """The Invoice column: a monthly row says what it is; its month already sits in the When column."""
    if invoice.label.startswith("Week "):
        return "Weekly billing"
    if invoice.label.startswith("Invoice "):  # a repeat by weeks
        return "Invoice"
    return "Monthly invoice" if invoice.label.startswith("Month ") else invoice.label


def _hidden_months(schedule: EngagementSchedule) -> list[int]:
    """Indexes of the monthly (or weekly) rows a collapse hides: all but the first and the final invoice (two or more, or none)."""
    last = len(schedule.invoices) - 1
    months = [i for i, inv in enumerate(schedule.invoices) if inv.label.startswith(("Month ", "Week ", "Invoice ")) and i != last]
    return months[1:] if len(months) >= 3 else []


def _payment_table(schedule: EngagementSchedule, collapse: bool) -> str:
    hidden = _hidden_months(schedule) if collapse else []
    rows = ["| When | Invoice | Amount | Cumulative |", "| --- | --- | ---: | ---: |"]
    for index, inv in enumerate(schedule.invoices):
        if index in hidden:
            if index == hidden[0]:
                before = schedule.invoices[index - 1].cumulative
                after = schedule.invoices[hidden[-1]].cumulative
                summed = (_cents(after) - _cents(before)) / 100
                first = schedule.invoices[index].label
                more = "weekly billings" if first.startswith("Week ") else "invoices" if first.startswith("Invoice ") else "monthly invoices"
                rows.append(f"| … | {len(hidden)} more {more} | {_invoice_money(schedule, summed)} | {_invoice_money(schedule, after)} |")
            continue
        rows.append(f"| {_cell_text(_when(schedule, inv))} | {_cell_text(_invoice_label(inv))} | {_invoice_money(schedule, inv.amount)} | "
                    f"{_invoice_money(schedule, inv.cumulative)} |")
    return "\n".join(rows)


def _rate_and_pace(schedule: EngagementSchedule) -> str | None:
    """The rate and weekly pace in the words and formats Pricing prints them; None when Pricing states neither."""
    from app.services.identity import current_identity, export_name

    if schedule.basis == "engine":
        return f"Team: {schedule.team}." if schedule.team else None
    rate = f"${schedule.billing_rate:,.2f}/hr".replace(".00/", "/") if schedule.billing_rate else None
    pace = f"{schedule.weekly_hours:g} hrs/week" if _finite_positive(schedule.weekly_hours) else None
    if export_name(current_identity()) != "Hoyack":  # as identity.in_plain_words has them in Pricing
        return " ".join(part for part in (f"Hourly rate: {rate}." if rate else "", f"Work each week: {pace}." if pace else "") if part) or None
    if rate and pace:
        return f"Blended billing rate of {rate}, at a recommended {pace}."
    if rate:
        return f"Blended billing rate of {rate}."
    return f"Recommended pace of {pace}." if pace else None


def _assumption_bullets(schedule: EngagementSchedule, draft) -> list[str]:
    """Deterministic facts Pricing already states: the rate and pace, then the deferred items. Never the pricing model's
    rationale, which is the pricing expert's internal reasoning."""
    bullets = [b for b in (_rate_and_pace(schedule),) if b]
    model = getattr(draft, "pricing_model", None)
    deferred = [" ".join(str(d).split()).rstrip(".;,: ") for d in (model.deferred_items if model else []) if d and str(d).strip()]
    deferred = [d for d in deferred if d]
    if deferred:
        bullets.append("Deferred to a later phase: " + "; ".join(deferred) + ".")
    return bullets


def out_of_scope(draft, limit: int | None) -> str:
    """The exclusions list: up to `limit` bullets (six when None), each clipped to 160 characters, with the pointer when cut."""
    items = [" ".join(str(s).split()) for s in (getattr(draft, "scope_limitations", None) or []) if str(s).strip()]
    if not items:
        return ""
    cap = 6 if limit is None else limit
    pointed = len(items) > cap or any(len(s) > 160 for s in items[:cap])
    lines = ["**Out of scope**", ""] + [f"- {_clip(s, 160)}" for s in items[:cap]]
    if pointed:
        lines += ["", OUT_OF_SCOPE_POINTER]
    return "\n".join(lines)


# (scope cell limit, collapse monthly rows, assumptions kept, out-of-scope bullets or None): the trim ladder, in order.
# Assumptions (at most two: rate and pace, deferred items) and exclusions are never trimmed below one bullet; the chart
# is never trimmed.
_TRIM_LEVELS = (
    (120, False, 2, None),  # untrimmed
    (80, False, 2, None),   # a: "What it delivers" cells to 80 characters
    (80, True, 2, None),    # b: monthly invoice rows collapsed
    (80, True, 2, 3),       # c: exclusions to 3 bullets plus the pointer
    (80, True, 1, 3),       # d: assumptions to 1 bullet (the rate and pace)
    (80, True, 1, 1),       # e: exclusions to 1 bullet plus the pointer
)


def _fee_in_parts(schedule: EngagementSchedule) -> bool:
    """A fixed monthly fee that is not one invoice for each month of its term, as Pricing names it: a part month at each
    end, or a repeat by weeks."""
    terms = schedule.terms
    return terms is not None and terms.type == "monthly_fee" and len(schedule.invoices) != terms.term_months


def _compose(schedule, draft, level, *, terms_text, scope_hidden, chart, whole=None) -> str:
    cell_limit, collapse, assumptions_kept, out_limit = level
    summary = _summary(schedule)
    if whole is not None and not schedule.prices_hidden:
        summary += " " + _whole_sentence(schedule, whole, bool(schedule.invoices and terms_text))
    parts = [summary, _scope_table(schedule, draft, cell_limit)]
    if schedule.invoices and terms_text:
        parts.append(_payment_table(schedule, collapse))
        # The rule in words where the table has no dates to show it, and under dates where a fixed fee is billed in parts.
        if schedule.invoice_rule and (schedule.start_date is None or _fee_in_parts(schedule)):
            parts.append(schedule.invoice_rule)
        if chart and len(schedule.invoices) >= 2:
            parts.append("<!-- chart:investment -->")
    bullets = _assumption_bullets(schedule, draft)[:assumptions_kept]
    if bullets:
        parts.append("\n".join(["**Assumptions**", ""] + [f"- {b}" for b in bullets]))
    if not scope_hidden:
        out = out_of_scope(draft, out_limit)
        if out:
            parts.append(out)
    return "\n\n".join(parts)


def glance_markdown(schedule: EngagementSchedule, draft, *, terms_text: str | None,
                    scope_hidden: bool, chart: bool, whole=None) -> str:
    """The glance section body, trimmed step by step until it fits one page; the chart is never trimmed.

    Every figure comes from `schedule`, but the whole price where a person added items in Pricing (`whole`, a
    quote.WholePrice); the draft supplies only scope, deferred-item and exclusions text. When the page still overflows
    after the last step it is returned as is and prints on a second page.
    """
    body = ""
    for level in _TRIM_LEVELS:
        body = _compose(schedule, draft, level, terms_text=terms_text, scope_hidden=scope_hidden, chart=chart, whole=whole)
        if _fits(body):
            break
    return body
