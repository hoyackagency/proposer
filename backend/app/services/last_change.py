"""A proposal's last change counts all work on it, not only what is saved on its own row.

``Proposal.updated_at`` already moves with the status, the settings, the contracts and the planning document settings.
The work saved in other tables calls ``touch`` in the transaction of that work: quote items and terms, a new price, a
saved draft, an answer to the review and the pass that applies it. Home's wheel and the proposals list read the date.
A review stays valid: what binds one leaves ``updated_at`` out (adversarial.packet.proposal_binding).
"""
from datetime import datetime, timezone
from uuid import UUID

from sqlmodel import Session

from app.models.proposal import Proposal


def touch(session: Session, proposal: Proposal | UUID | None, *, at: datetime | None = None) -> None:
    """Set the proposal's last change to now (or ``at``). Nothing is committed: the caller's commit saves it with the
    work itself. A proposal the session cannot read (another organization's, or one that is gone) is left alone."""
    if isinstance(proposal, UUID):
        proposal = session.get(Proposal, proposal)
    if proposal is None:
        return
    proposal.updated_at = at or datetime.now(timezone.utc)
    session.add(proposal)
