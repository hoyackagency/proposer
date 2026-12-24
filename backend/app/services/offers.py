"""What stops a saved client export because the offer it states cannot hold (17-11). Release 1: the expired date only.

It runs before the validity date is stamped. `force` and the export check settings do not affect it."""

from datetime import date

from app.models import Proposal
from app.services.commercial import is_expired


class OfferRefused(Exception):
    """A saved export refused with no override; a person clears it by changing the proposal. The routes answer 409."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def export_guard(proposal: Proposal, *, today: date) -> None:
    """Refuses a chosen date that has passed. A passed default date is a warning of the export check, not a refusal."""
    if proposal.validity_mode == "date" and is_expired(proposal, today=today):
        raise OfferRefused("proposal_expired", f"This proposal expired on {proposal.valid_until:%B %-d, %Y}. "
                                               "Choose a new date or remove it.")
