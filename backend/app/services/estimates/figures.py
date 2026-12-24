"""The low and the high a person typed for a proposal's hours (17-14 section 5.6), and what the cone draws from them.

They are kept per part: a task of a planned price, or a milestone where the proposal has no parts. Milestones are only
grouped when this is read, so new groups change nothing. `expected` is kept with each, so a part whose hours have changed
is asked again. They change no price, no hours and no text.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlmodel import Session

from app.models import Proposal
from app.services.estimates import store

WHOLE = "whole"


@dataclass(frozen=True)
class Part:
    key: str
    name: str
    hours: Decimal  # expected: before any allowance


@dataclass(frozen=True)
class Step:
    id: str
    label: str
    week: str | None
    parts: tuple[str, ...]


@dataclass(frozen=True)
class Work:
    """The hours a proposal has now: its parts, the milestones they stand in, and the hours its price covers."""

    unit: str  # "milestone" | "part"
    parts: tuple[Part, ...]
    steps: tuple[Step, ...]
    priced: Decimal

    @property
    def expected(self) -> Decimal:
        return sum((part.hours for part in self.parts), Decimal(0))


def _engine_work(view) -> Work:
    start, ends = date.fromisoformat(view.start_date), {d["id"]: d["end_date"] for d in view.milestone_dates}

    def week(milestone_id: str) -> str | None:
        return str(round((date.fromisoformat(ends[milestone_id]) - start).days / 7, 2)) if milestone_id in ends else None

    priced = Decimal(view.hours[f"P{view.priced_percentile}"])
    blocks = {b.get("package_id") or b["id"]: b for b in view.delivery_blocks or []}
    if blocks:
        parts = tuple(Part(key, b["title"], Decimal(str(b["hours"]))) for key, b in blocks.items())
        whole = sorted(r for m in view.milestones for r in m["r_ids"]) == sorted(blocks)
        if whole and len(view.milestones) >= 2:
            return Work("milestone", parts, tuple(Step(m["id"], m.get("label") or " and ".join(m["titles"][:2]) or m["id"], week(m["id"]),
                                                       tuple(m["r_ids"])) for m in view.milestones), priced)
        return Work("part", parts, tuple(Step(p.key, p.name, None, (p.key,)) for p in parts), priced)
    share = Decimal(view.hours["P50"]) / priced if priced else Decimal(1)  # its milestones carry the hours of the price
    names = {m["id"]: m.get("label") or " and ".join(m["titles"][:2]) or m["id"] for m in view.milestones}
    parts = tuple(Part(m["id"], names[m["id"]], (Decimal(str(m["hours"])) * share).quantize(Decimal("0.1"))) for m in view.milestones)
    return Work("milestone", parts, tuple(Step(p.key, p.name, week(p.key), (p.key,)) for p in parts), priced)


def _draft_work(model) -> Work:
    parts = tuple(Part(f"m{number}", m.milestone, Decimal(str(m.hours))) for number, m in enumerate(model.milestones, 1))
    steps = tuple(Step(p.key, p.name, str(m.end_week) if getattr(m, "end_week", None) else None, (p.key,))
                  for p, m in zip(parts, model.milestones))
    return Work("milestone", parts, steps, sum((p.hours for p in parts), Decimal(0)))


def work(session: Session, proposal: Proposal) -> Work | None:
    """The proposal's hours, or None when it has none a range could be typed for: typed prices, a marketplace proposal, a
    planning fee, no draft."""
    from app.services import proposal_writer_service as writer
    from app.services.commercial import is_marketplace
    from app.services.document_service import latest_proposal_draft
    from app.services.engine_pricing import engine_offer_view

    if is_marketplace(proposal) or store.types_prices(proposal, session):
        return None
    view = engine_offer_view(session, proposal)
    if view is not None:
        return _engine_work(view)
    if proposal.proposal_template == "gov" or writer.is_planning_run(writer._latest_writer_run(session, proposal.id)):
        return None
    model = getattr(latest_proposal_draft(session, proposal.id), "pricing_model", None)
    found = _draft_work(model) if model is not None and model.milestones else None
    return found if found and found.expected > 0 else None


def problems(found: Work, kind: str, rows: dict[str, tuple[Decimal, Decimal]]) -> list[str]:
    """Why these figures cannot be saved, in the words the page shows."""
    expected = {WHOLE: ("The whole job", found.expected)} if kind == WHOLE else {p.key: (p.name, p.hours) for p in found.parts}
    out = []
    for key, (name, hours) in expected.items():
        if key not in rows:
            out.append(f"Enter a low and a high for {name}.")
            continue
        low, high = rows[key]
        if low > hours:
            out.append(f"{name}: the low is above the expected {hours:,.1f} hours.")
        if high < hours:
            out.append(f"{name}: the high is below the expected {hours:,.1f} hours.")
    if unknown := set(rows) - set(expected):
        out.append(f"{len(unknown)} of the parts are no longer in this proposal. Reload the page.")
    return out


def current(found: Work | None, stored: dict | None) -> tuple[dict | None, bool]:
    """The typed range where it still belongs to the hours, and whether the hours have changed since."""
    if found is None or not stored:
        return None, False
    now = {WHOLE: found.expected} if stored["kind"] == WHOLE else {p.key: p.hours for p in found.parts}
    same = now.keys() == stored["rows"].keys() and all(Decimal(stored["rows"][key]["expected"]) == hours for key, hours in now.items())
    return (stored, False) if same else (None, True)


def high_total(stored: dict) -> Decimal:
    return sum((Decimal(row["high"]) for row in stored["rows"].values()), Decimal(0))


def own_range(session: Session, proposal: Proposal) -> dict | None:
    """The cone's figures from the typed low and high, as running totals (17-15 section 2.7), or None."""
    found = work(session, proposal)
    stored, _ = current(found, store.newest(session, proposal.id).get("ranges"))
    if stored is None or found is None:
        return None
    if stored["kind"] == WHOLE:
        row = stored["rows"][WHOLE]
        low, high = (Decimal(row[side]) / found.expected for side in ("low", "high"))
        edges = {p.key: (p.hours * low, p.hours, p.hours * high) for p in found.parts}
    else:
        edges = {p.key: (Decimal(stored["rows"][p.key]["low"]), p.hours, Decimal(stored["rows"][p.key]["high"])) for p in found.parts}
    steps, totals = [], [Decimal(0)] * 3
    for step in found.steps:
        totals = [total + sum((edges[key][side] for key in step.parts), Decimal(0)) for side, total in enumerate(totals)]
        low, likely, high = (format(total.quantize(Decimal("0.01")).normalize(), "f") for total in totals)
        steps.append({"id": step.id, "label": step.label, "week": step.week, "low": low, "likely": likely, "high": high})
    return {"basis": stored["kind"], "unit": found.unit, "steps": steps, "with_ai": None, "trials": None}
