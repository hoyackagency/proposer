"""The engagement schedule: phases and invoices built once, read by the glance page and the charts (WS12).

Pure: no database, no browser. Two bases feed the same shape: the writer's pricing model (weeks from kickoff, no
calendar dates) and the engine offer (real dates). Money is computed here and never recomputed downstream.
"""
from __future__ import annotations

import math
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


def _cents(value: float) -> float:
    return round(value + 0.0, 2)


def _finite_positive(value: float) -> bool:
    return math.isfinite(value) and value > 0


def _close(raw: list[tuple[str, float, date | None, float]], total: float) -> list[Invoice]:
    """Turn (label, week, date, amount) rows into invoices: cents each, the last absorbs rounding so the sum is total."""
    invoices: list[Invoice] = []
    running = 0.0
    for index, (label, week, when, amount) in enumerate(raw):
        amount = _cents(total - running) if index == len(raw) - 1 else _cents(amount)
        running = _cents(running + amount)
        invoices.append(Invoice(label, week, when, amount, running))
    return invoices


def _share(prices: list[float], index: int, deposit: float) -> float:
    whole = sum(prices)
    return deposit * (prices[index] / whole if whole > 0 else 1 / len(prices))


def _model_invoices(terms: PaymentTerms, phases: list[Phase], total: float, weekly_burn: float, weeks: float) -> list[Invoice]:
    deposit = _cents(total * terms.advance_percent / 100)
    raw: list[tuple[str, float, date | None, float]] = []
    if terms.type == "upwork_escrow":
        for phase in phases:
            advance = _cents(phase.price * terms.advance_percent / 100)
            if advance > 0:
                raw.append((f"{phase.id} advance", phase.begin, None, advance))
            raw.append((f"{phase.id} balance", phase.end, None, phase.price - advance))
    else:
        if deposit > 0:
            raw.append(("Deposit", 0.0, None, deposit))
        if terms.type == "net":
            prices = [p.price for p in phases]
            for index, phase in enumerate(phases):
                raw.append((f"{phase.id} acceptance", phase.end, None, phase.price - _share(prices, index, deposit)))
        elif terms.type == "substantial_completion":
            raw.append(("Substantial completion", weeks, None, total - deposit))
        else:  # deposit_monthly
            paid, previous, month = deposit, 0.0, 1
            while WEEKS_PER_MONTH * month < weeks:
                week = WEEKS_PER_MONTH * month
                amount = min(weekly_burn * (week - previous), total - paid)
                if amount > 0:
                    raw.append((f"Month {month}", week, None, amount))
                    paid += amount
                previous, month = week, month + 1
            raw.append(("Final", weeks, None, total - paid))
    return _close(raw, total)


def from_pricing_model(model: PricingCostModel, terms: PaymentTerms | None) -> EngagementSchedule | None:
    """The schedule from the writer's pricing model; None when the model is degenerate (no page, no charts)."""
    weeks = float(model.timeline_weeks)
    total_hours, total_price = float(model.total_hours), float(model.total_budget)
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
    invoices = _model_invoices(terms, phases, total_price, weekly_burn if math.isfinite(weekly_burn) else 0.0, weeks) if terms else []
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
            row = by_id.get(mid)
            advance = float(row["advance"]) if row else 0.0
            balance = float(row["balance"]) if row else 0.0
            price = float(amounts[mid]) if mid in amounts else advance + balance
            phases.append(Phase(mid, mid, float(m["hours"]), price, _weeks_between(start, begin_date),
                                _weeks_between(start, end_date), begin_date, end_date))
            if row:
                if advance > 0:
                    raw.append((f"{mid} advance", _weeks_between(start, begin_date), begin_date, advance))
                raw.append((f"{mid} balance", _weeks_between(start, end_date), end_date, balance))
            begin_date = end_date
        weeks = _weeks_between(start, date.fromisoformat(view.row["end_date"]))
        target = date.fromisoformat(view.target_date) if view.target_date else None
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return None
    if weeks <= 0:
        return None
    return EngagementSchedule("engine", start, total_hours, fee, total_hours / weeks, fee / weeks, weeks, phases,
                              _close(raw, fee) if raw else [], terms, target)
