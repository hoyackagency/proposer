"""The short Upwork letter structure a proposal's offering supplies when the request carries none."""

from __future__ import annotations

from sqlmodel import Session

from app.core.tenancy import campaign_for_proposal
from app.models import Proposal
from app.schemas.proposal_writer import LetterStructure, SourcedExperience
from app.services import company_profile, offerings

MAX_SOURCED = 5


def offering_letter_structure(session: Session, proposal: Proposal) -> LetterStructure | None:
    """None without an offering or an offering structure. Client names never enter the sourced facts."""
    if proposal.offering_id is None:
        return None
    campaign = campaign_for_proposal(session, proposal, proposal.offering_id)
    if campaign is None:
        return None
    profile = offerings.offering_profile(campaign)
    if profile.structure is None:
        return None
    entries = [e for e in company_profile.get_profile(session, proposal.organization_id).past_performance
               if e.active and profile.key in e.offerings][:MAX_SOURCED]
    sourced = [SourcedExperience(name=e.title[:80], detail=e.client_type[:80]) for e in entries]
    return LetterStructure(**profile.structure.model_dump(), sourced_experience=sourced)
