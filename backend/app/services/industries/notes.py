"""What the writer is told about the kind of work: what to cover, and what the client has not said yet.

For the writer's own task text only (the ordinary proposal, the story of a planning proposal, both parts of a bid and the
revision after a review). Never for estimating, sizing or pricing: those read no notes about the trade.
"""

from __future__ import annotations

from sqlmodel import Session

from app.models import Proposal
from app.services.industries.questions import asked
from app.services.industries.resolve import kind_of_work


def writer_note(session: Session, proposal: Proposal, *, fixed_price: bool) -> str:
    """The text to add to the writer's task, or "" for a proposal without a kind of work (an older one, a private draft,
    the internal workspace, a General one): its prompt stays as it was. `fixed_price`: the method the price really uses."""
    kind = kind_of_work(session, proposal)
    if kind.industry is None:
        return ""
    lines = [f"Kind of work: {kind.name}. {kind.industry.note}"] if kind.industry.note else []
    open_items = [item for item in asked(session, proposal, kind.industry) if item.needed and not item.text]
    quantities = ", ".join(item.label[0].lower() + item.label[1:] for item in open_items if item.label)
    questions = " ".join(f'"{item.ask}"' for item in open_items if not item.label)
    if open_items:
        missing = [f"Not stated by the client: {quantities}."] if quantities else []
        if questions:
            missing.append(f"Not answered: {questions}")
        missing.append("If the text relies on one of these, state it as our assumption and say it must be confirmed.")
        if quantities and fixed_price:
            missing.append("Name the quantity the price covers, as our assumption.")
        lines.append(" ".join(missing))
    return "\n".join(lines)
