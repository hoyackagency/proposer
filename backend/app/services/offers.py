"""What an offer allows: which saved exports are refused because the offer they state cannot hold (17-11; release 1 has
the expired date only), and what no longer changes once the proposal was sent (17-15).

`export_guard` runs before the validity date is stamped. `force` and the export check settings do not affect it."""

from datetime import date

from app.models import Proposal
from app.services.commercial import is_expired


SENT_LOCK = "This proposal was sent, so what it shows can't change. Set it back to Draft to change it."


def is_draft(proposal: Proposal) -> bool:
    """Whether what the proposal shows (graphs, the at-a-glance page, the cover) may still change. Every other status
    means it left: sent, pending, accepted, declined."""
    return (proposal.status or "draft") == "draft"


class OfferRefused(Exception):
    """A saved export refused with no override; a person clears it by changing the proposal. The routes answer 409."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def export_guard(proposal: Proposal, *, open_day: date) -> None:
    """Refuses a chosen date that has passed. A passed default date is a warning of the export check, not a refusal."""
    if proposal.validity_mode == "date" and is_expired(proposal, open_day=open_day):
        raise OfferRefused("proposal_expired", f"This proposal expired on {proposal.valid_until:%B %-d, %Y}. "
                                               "Choose a new date or remove it.")
