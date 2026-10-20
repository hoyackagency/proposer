"""The engagement schedule: phases and invoices built once, read by the glance page and the charts (WS12).

Pure: no database, no browser. Two bases feed the same shape: the writer's pricing model (weeks from kickoff, no
calendar dates) and the engine offer (real dates). Money is computed here and never recomputed downstream.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel
from app.services.engine_pricing import OfferView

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
    for label, week, when, amount in raw:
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


def _model_invoices(terms: PaymentTerms, phases: list[Phase], total: int, weekly_burn: float, weeks: float) -> list[Invoice]:
    deposit = _cents(total / 100 * terms.advance_percent / 100)
    allocated = _allocate([p.price for p in phases], total)
    raw: list[Row] = []
    if terms.type == "upwork_escrow":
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
        else:  # deposit_monthly
            remaining, previous, month = total - deposit, 0.0, 1
            while remaining > 0 and WEEKS_PER_MONTH * month < weeks:
                week = WEEKS_PER_MONTH * month
                amount = min(_cents(weekly_burn * (week - previous)), remaining)
                if amount > 0:
                    raw.append((f"Month {month}", week, None, amount))
                    remaining -= amount
                previous, month = week, month + 1
            if remaining > 0:
                raw.append(("Final", weeks, None, remaining))
    return _close(raw)


def from_pricing_model(model: PricingCostModel, terms: PaymentTerms | None) -> EngagementSchedule | None:
    """The schedule from the writer's pricing model; None when the model is degenerate (no page, no charts)."""
    weeks = float(model.timeline_weeks)
    total_hours, total_price = float(model.total_hours), _cents(float(model.total_budget)) / 100
    if not model.milestones or weeks < 1 or not (_finite_positive(total_hours) and _finite_positive(total_price)):
        return None
    hours = [max(float(m.hours), 0.0) if math.isfinite(float(m.hours)) else 0.0 for m in model.milestones]
    weekly_hours = float(model.recommended_weekly_hours)
    lengths = [h / weekly_hours for h in hours] if _finite_positive(weekly_hours) else list(hours)
    if not _finite_positive(sum(lengths)):
        lengths = [1.0] * len(hours)
    scale = weeks / sum(lengths)
    phases, begin = [], 0.0
    for index, (m, h, length) in enumerate(zip(model.milestones, hours, lengths)):
        end = weeks if index == len(hours) - 1 else begin + length * scale
        price = float(m.estimate) if math.isfinite(float(m.estimate)) else 0.0
        phases.append(Phase(m.milestone, m.milestone, h, price, begin, end, None, None))
        begin = end
    weekly_burn = float(model.weekly_burn)
    invoices = _model_invoices(terms, phases, _cents(total_price), weekly_burn if math.isfinite(weekly_burn) else 0.0, weeks) if terms else []
    return EngagementSchedule("model", None, total_hours, total_price, weekly_hours, weekly_burn, weeks, phases, invoices, terms, None)


def _weeks_between(start: date, when: date) -> float:
    return (when - start).days / 7


def from_offer_view(view: OfferView, terms: PaymentTerms | None) -> EngagementSchedule | None:
    """The schedule from the engine offer: real dates; each advance falls at its milestone's start, each balance at its end."""
    try:
        start = date.fromisoformat(view.start_date)
        ends = {d["id"]: date.fromisoformat(d["end_date"]) for d in view.milestone_dates}
        fee, total_hours = float(view.row["fee"]), float(view.hours["P70"])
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
    return EngagementSchedule("engine", start, total_hours, fee, total_hours / weeks, fee / weeks, weeks, phases,
                              _close(raw), terms, target)


_TERMS_PARAGRAPH = re.compile(r"Payment terms:.*?(?=\n\n|\Z)", re.S)
_UPWORK_ADVANCE = re.compile(r"For each milestone, (\d+(?:\.\d+)?)% of the milestone price is paid through Upwork")
_ESCROW_ONLY = re.compile(r"100% of each milestone price is funded in (?:Upwork )?escrow")
_ESCROW_ADVANCE = re.compile(r"invoice (\d+(?:\.\d+)?)% of each milestone price as an advance")
_DEPOSIT = re.compile(r"invoice (\d+(?:\.\d+)?)% of the approved project budget up front as a project deposit")
_DAYS_AFTER = re.compile(r"payment due (\d+) days after")
_DUE_WITHIN = re.compile(r"Invoices are due within (\d+) days")
_REVIEW = re.compile(r"(\d+) business days to review")


def terms_from_pricing_text(text: str) -> PaymentTerms | None:
    """The terms Proposer itself wrote into a Pricing section, read back from its own template sentences.

    Only the vocabulary of `_structured_payment_terms`, `_escrow_text`, `PRICING_PAYMENT_TERMS` and the free-text
    parser's templates is recognised; a reworded or hand-written sentence gives None (no terms, no payment table)."""
    matches = _TERMS_PARAGRAPH.findall(text or "")
    if not matches:
        return None
    sentence = matches[-1]
    review = _REVIEW.search(sentence)
    review_days = int(review.group(1)) if review else None
    deposit = _DEPOSIT.search(sentence)
    advance = float(deposit.group(1)) if deposit else 0.0
    kind, net_days = None, None
    if match := _UPWORK_ADVANCE.search(sentence) or _ESCROW_ADVANCE.search(sentence):
        kind, advance = "upwork_escrow", float(match.group(1))
    elif _ESCROW_ONLY.search(sentence):
        kind, advance = "upwork_escrow", 0.0
    elif "upon substantial completion" in sentence:
        kind = "substantial_completion"
    elif "on acceptance of each milestone" in sentence:
        kind = "net"
    elif "invoice monthly based on time accrued" in sentence:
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
        return PaymentTerms(type=kind, advance_percent=advance, review_days=review_days, net_days=net_days)
    except ValueError:
        return None


def resolve_schedule_terms(proposal, profile, draft) -> PaymentTerms | None:
    """Stored or default terms (with the Upwork-safe override), else the terms the draft's own Pricing text states, else None."""
    from app.services.export_check.facts import resolve_terms

    terms = resolve_terms(proposal, profile)
    if terms is not None:
        return terms
    return terms_from_pricing_text(getattr(draft, "pricing", "") or "")


# --- The "Engagement at a Glance" page (WS12): a budgeted, one-page layout --------------------------------------------

GLANCE_HEADING = "Engagement at a Glance"
OUT_OF_SCOPE_POINTER = "See Scope Limitations (Phase 1)."
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def glance_units(body: str) -> int:
    """The print-unit estimate the document layout uses for this section."""
    from app.services.document_service import _estimate_print_units  # lazy: document_service imports this package's siblings

    return _estimate_print_units(GLANCE_HEADING, body)


def _fits(body: str) -> bool:
    from app.services.document_service import PAGE_UNIT_CAPACITY

    return glance_units(body) <= PAGE_UNIT_CAPACITY


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _cell_text(text: str) -> str:
    return text.replace("|", "/")


def _first_sentence(text: str) -> str:
    text = " ".join(str(text or "").split())
    return _SENTENCE_END.split(text, maxsplit=1)[0] if text else ""


def _number(value: float) -> str:
    return f"{round(value):,}"


def _summary(schedule: EngagementSchedule) -> str:
    from app.services.engine_pricing_render import day, money

    count = len(schedule.phases)
    noun = "milestone" if count == 1 else "milestones"
    weeks = max(round(schedule.timeline_weeks), 1)
    line = (f"{count} {noun}, about {_number(schedule.total_hours)} hours over {weeks} {'week' if weeks == 1 else 'weeks'} "
            f"at roughly {_number(schedule.weekly_hours)} hours a week, for {money(schedule.total_price)}.")
    if schedule.basis == "engine" and schedule.phases and schedule.phases[-1].end_date:
        end = schedule.phases[-1].end_date
        line += f" Estimated completion {day(end.isoformat())}"
        if schedule.target_date:
            state = "met" if end <= schedule.target_date else "not met at this team size"
            line += f"; the target date {day(schedule.target_date.isoformat())} is {state}"
        line += "."
    return line


def _phase_scope(schedule: EngagementSchedule, draft) -> dict[str, str]:
    model = getattr(draft, "pricing_model", None)
    by_name = {m.milestone: m.scope for m in model.milestones} if model else {}
    edited = getattr(draft, "milestone_scope", None) or {}
    return {p.id: by_name.get(p.id) or edited.get(p.id) or "" for p in schedule.phases}


def _scope_table(schedule: EngagementSchedule, draft, cell_limit: int) -> str:
    from app.services.engine_pricing_render import money

    scopes = _phase_scope(schedule, draft)
    rows = ["| Milestone | What it delivers | Hours | Price |", "| --- | --- | ---: | ---: |"]
    for p in schedule.phases:
        delivers = _clip(_first_sentence(scopes[p.id]), cell_limit)
        rows.append(f"| {_cell_text(p.label)} | {_cell_text(delivers)} | {_number(p.hours)} | {money(p.price)} |")
    return "\n".join(rows)


def _when(schedule: EngagementSchedule, invoice: Invoice) -> str:
    from app.services.engine_pricing_render import day

    if schedule.basis == "engine" and invoice.date:
        return day(invoice.date.isoformat())
    if invoice.label.startswith("Month "):
        return invoice.label
    return "Kickoff" if invoice.week <= 0 else f"Week {max(round(invoice.week), 1)}"


def _payment_table(schedule: EngagementSchedule, collapse: bool) -> str:
    from app.services.engine_pricing_render import money

    last_index = len(schedule.invoices) - 1  # the final invoice always stays
    monthly = [i for i, inv in enumerate(schedule.invoices) if inv.label.startswith("Month ") and i != last_index]
    hidden = monthly[2:] if collapse and len(monthly) >= 4 else []
    rows = ["| When | Invoice | Amount | Cumulative |", "| --- | --- | ---: | ---: |"]
    for index, inv in enumerate(schedule.invoices):
        if index in hidden:
            if index == hidden[0]:
                rows.append(f"| … | {len(hidden)} more monthly invoices | | {money(schedule.invoices[hidden[-1]].cumulative)} |")
            continue
        rows.append(f"| {_cell_text(_when(schedule, inv))} | {_cell_text(inv.label)} | {money(inv.amount)} | {money(inv.cumulative)} |")
    return "\n".join(rows)


def _assumption_bullets(draft) -> list[str]:
    model = getattr(draft, "pricing_model", None)
    if not model:
        return []
    bullets = [s.strip() for s in _SENTENCE_END.split(" ".join((model.constraint_rationale or "").split())) if s.strip()][:5]
    deferred = [d.strip() for d in model.deferred_items if d and d.strip()]
    if deferred:
        bullets.append("Deferred to a later phase: " + "; ".join(deferred) + ".")
    return bullets


def _out_of_scope(draft, limit: int | None) -> str:
    """`limit` None is the untrimmed list (up to six bullets); 0 is the pointer alone."""
    items = [" ".join(str(s).split()) for s in (getattr(draft, "scope_limitations", None) or []) if str(s).strip()]
    if not items:
        return ""
    cap = 6 if limit is None else limit
    shown = [_clip(s, 160) for s in items[:cap]]
    pointed = len(items) > cap or any(len(s) > 160 for s in items[:cap])
    lines = ["**Out of scope**", ""] + [f"- {s}" for s in shown]
    if pointed:
        lines += ["", OUT_OF_SCOPE_POINTER] if shown else [OUT_OF_SCOPE_POINTER]
    return "\n".join(lines)


# (scope cell limit, assumptions kept, out-of-scope bullets or None, collapse monthly rows): the five-step trim order.
_TRIM_LEVELS = (
    (120, 5, None, False),  # untrimmed
    (80, 5, None, False),   # 1: "What it delivers" cells to 80 characters
    (80, 3, None, False),   # 2: assumptions to 3 bullets
    (80, 0, None, False),   # 2: then none
    (80, 0, 3, False),      # 3: out of scope to 3 bullets plus the pointer
    (80, 0, 0, False),      # 3: then the pointer alone
    (80, 0, 0, True),       # 4: monthly invoice rows collapsed (5: the summary line is never trimmed)
)


def _compose(schedule, draft, level, *, terms_text, support_text, scope_hidden, chart) -> str:
    cell_limit, assumptions_kept, out_limit, collapse = level
    parts = [_summary(schedule), _scope_table(schedule, draft, cell_limit)]
    if schedule.invoices and terms_text:
        parts.append(_payment_table(schedule, collapse))
        caption = " ".join(t for t in (terms_text.strip(), (support_text or "").strip()) if t)
        parts.append(caption)
        if chart and len(schedule.invoices) >= 2:
            parts.append("<!-- chart:investment -->")
    bullets = _assumption_bullets(draft)[:assumptions_kept]
    if bullets:
        parts.append("\n".join(["**Assumptions**", ""] + [f"- {b}" for b in bullets]))
    if not scope_hidden:
        out = _out_of_scope(draft, out_limit)
        if out:
            parts.append(out)
    return "\n\n".join(parts)


def glance_markdown(schedule: EngagementSchedule, draft, *, terms_text: str | None, support_text: str | None,
                    scope_hidden: bool, chart: bool) -> str:
    """The glance section body, trimmed step by step until it fits one page; the chart is never trimmed.

    Every figure comes from `schedule`; the draft supplies only scope, assumptions and exclusions text. When the page
    still overflows after every step it is returned as is and prints on a second page.
    """
    body = ""
    for level in _TRIM_LEVELS:
        body = _compose(schedule, draft, level, terms_text=terms_text, support_text=support_text, scope_hidden=scope_hidden, chart=chart)
        if _fits(body):
            break
    return body
