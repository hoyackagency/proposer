"""Bind a proposal to an offering (a line of business) and resolve its review gate."""

from __future__ import annotations

import json

from sqlmodel import Session

from app.models import Campaign, Proposal
from app.services import offerings
from app.services.planning_documents import service as planning

# Request field -> the proposal attribute it sets. A field the caller sent beats the offering.
PLANNING_FIELDS = ("document_profile", "planning_document_kinds", "bidding_methodology", "max_block_hours")


def resolve_offering(session: Session, key: str) -> Campaign:
    """The active offering for a key; LookupError when missing, ValueError when inactive."""
    campaign = offerings.get_offering(session, key)
    if not campaign.is_active:
        raise ValueError(f"Offering {key!r} is inactive")
    return campaign


def bind_offering(session: Session, proposal: Proposal, key: str, *, explicit: set[str]) -> Proposal:
    """Set the owning offering and apply its planning to fields the caller did not send.

    Planning is applied only while the proposal still has default settings (general / sfp / no cap / no selection), so
    settings the owner already chose are never overwritten. A disabled offering planning leaves the settings alone.
    """
    campaign = resolve_offering(session, key)
    planning_profile = offerings.offering_profile(campaign).planning

    proposal.offering_id = campaign.id
    ids = json.loads(proposal.campaign_ids_json or "[]")
    ids = [str(campaign.id)] + [item for item in ids if str(item) != str(campaign.id)]
    proposal.campaign_ids_json = json.dumps(ids)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)

    if not planning_profile.enabled:
        return proposal

    # "Still default" is judged on the fields the caller did not send: those were just set by the request itself.
    defaults = {
        "document_profile": proposal.document_profile == "general",
        "planning_document_kinds": not proposal.planning_document_kinds,
        "bidding_methodology": proposal.bidding_methodology == "sfp",
        "max_block_hours": proposal.max_block_hours is None,
    }
    open_fields = [field for field in PLANNING_FIELDS if field not in explicit]
    if not all(defaults[field] for field in open_fields):
        return proposal
    wanted = {
        "document_profile": ("profile", planning_profile.document_profile),
        "planning_document_kinds": ("kinds", list(planning_profile.kinds)),
        "bidding_methodology": ("methodology", planning_profile.methodology),
        "max_block_hours": ("max_block_hours", planning_profile.max_block_hours),
    }
    options = dict(wanted[field] for field in open_fields)
    if not options:
        return proposal
    return planning.update_settings(session, proposal.id, **options)


def effective_review_gate(session: Session, proposal: Proposal) -> bool:
    """The proposal's own gate if set, else its offering's default, else off."""
    if proposal.review_gate is not None:
        return proposal.review_gate
    if proposal.offering_id is not None:
        campaign = session.get(Campaign, proposal.offering_id)
        if campaign is not None:
            return bool(campaign.review_gate_default)
    return False


def read_with_offering(session: Session, proposal: Proposal):
    """ProposalRead with the offering key and effective review gate filled in."""
    from app.schemas.proposal import ProposalRead

    read = ProposalRead.model_validate(proposal)
    campaign = session.get(Campaign, proposal.offering_id) if proposal.offering_id else None
    return read.model_copy(update={
        "offering_key": campaign.offering_key if campaign else None,
        "effective_review_gate": effective_review_gate(session, proposal),
    })
