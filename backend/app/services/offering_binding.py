"""Bind a proposal to an offering (a line of business) and resolve its review gate."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from uuid import UUID

from sqlmodel import Session, select

from app.core.tenancy import campaign_for_proposal
from app.models import Campaign, PlanningDocument, Proposal
from app.schemas.org_settings import CommercialSettings
from app.services import offerings
from app.services.planning_documents import service as planning
from app.services.planning_documents import templates
from app.services.settings_store import get_org_settings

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

    Planning is applied only while the proposal still has default settings (general / sfp, or the organization's
    document defaults and implicit planning choices) or exactly what its previous offering put there, so settings the owner
    already chose are never overwritten. Once the proposal has planning documents, nothing changes by itself. An offering
    with planning disabled takes back what the previous one put there, and leaves other settings alone.
    """
    campaign = resolve_offering(session, key)
    previous = campaign_for_proposal(session, proposal, proposal.offering_id)
    _set_campaign(proposal, campaign)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)

    if session.exec(select(PlanningDocument.id).where(PlanningDocument.proposal_id == proposal.id).limit(1)).first():
        return proposal
    options = _planning_options(session, proposal, campaign, explicit, previous)
    if not options:
        return proposal
    return planning.update_settings(session, proposal.id, **options)


def apply_new_offering(session: Session, proposal: Proposal, campaign: Campaign, previous: Campaign | None = None) -> None:
    """Apply an already tenant-validated offering before the proposal's first write. `previous`: the one it replaces."""
    _set_campaign(proposal, campaign)
    options = _planning_options(session, proposal, campaign, set(), previous)
    if options:
        proposal.document_profile = options["profile"]
        proposal.planning_document_kinds_json = json.dumps(options["kinds"])
        proposal.bidding_methodology = options["methodology"]
        proposal.max_block_hours = options["max_block_hours"]


def _set_campaign(proposal: Proposal, campaign: Campaign) -> None:
    proposal.offering_id = campaign.id
    ids = json.loads(proposal.campaign_ids_json or "[]")
    proposal.campaign_ids_json = json.dumps([str(campaign.id), *[item for item in ids if str(item) != str(campaign.id)]])


def _planning_options(session: Session, proposal: Proposal, campaign: Campaign, explicit: set[str],
                      previous: Campaign | None = None) -> dict:
    """The planning choices to set, or {} to leave them alone. They belong together: they are set only while all of them are
    still our defaults, or all of them are what the previous service put there. One change by a person keeps them all."""
    planning_profile = offerings.offering_profile(campaign).planning
    # Only the fields the caller did not send are judged and set: the others were just set by the request itself.
    open_fields = [field for field in PLANNING_FIELDS if field not in explicit]
    organization = get_org_settings(session, proposal).document_defaults
    before = offerings.offering_profile(previous).planning if previous is not None else None
    replaces = before is not None and before.enabled and all(
        getattr(proposal, field) == value for field, value in _planning_values(session, proposal, before).items()
        if field in open_fields)
    if planning_profile.enabled:
        # A field holding the organization's document default (what an omitted field is created with) is still default.
        kinds, cap = templates.creation_fill(session, proposal.organization_id, proposal.document_profile,
                                             proposal.bidding_methodology, warn=False)
        defaults = {
            "document_profile": proposal.document_profile in ("general", organization.document_profile),
            "planning_document_kinds": not proposal.planning_document_kinds or proposal.planning_document_kinds == kinds,
            "bidding_methodology": proposal.bidding_methodology in ("sfp", organization.bidding_methodology),
            "max_block_hours": proposal.max_block_hours in (None, cap),
        }
        if not replaces and not all(defaults[field] for field in open_fields):
            return {}
        wanted = _planning_values(session, proposal, planning_profile)
    elif replaces:
        # The new service has no planning choices, so the proposal gets what it would have had without a service.
        profile, methodology = (getattr(proposal if field in explicit else organization, field)
                                for field in ("document_profile", "bidding_methodology"))
        kinds, cap = templates.creation_fill(session, proposal.organization_id, profile, methodology, warn=False)
        wanted = {"document_profile": profile, "planning_document_kinds": kinds, "bidding_methodology": methodology,
                  "max_block_hours": cap}
    else:
        return {}
    return {OPTION[field]: wanted[field] for field in open_fields}


OPTION = {"document_profile": "profile", "planning_document_kinds": "kinds", "bidding_methodology": "methodology",
          "max_block_hours": "max_block_hours"}  # as planning.update_settings names them


def _planning_values(session: Session, proposal: Proposal, planning_profile) -> dict:
    """What a service's planning choices are on a proposal. A removed workspace template is still a label on its
    offering. The other choices remain usable without assigning a missing key to a new bid."""
    profile = planning_profile.document_profile
    try:
        templates.resolve(session, proposal.organization_id, profile)
    except ValueError:
        profile = "general"
    return {"document_profile": profile, "planning_document_kinds": list(planning_profile.kinds),
            "bidding_methodology": planning_profile.methodology, "max_block_hours": planning_profile.max_block_hours}


def _offering(session: Session, proposal: Proposal, preloaded: Mapping[UUID, Campaign] | None) -> Campaign | None:
    """The proposal's offering, from `preloaded` when given (a missing id there means no offering), else the session."""
    if proposal.offering_id is None:
        return None
    if preloaded is not None:
        campaign = preloaded.get(proposal.offering_id)
        return campaign if campaign and campaign.organization_id == proposal.organization_id else None
    return campaign_for_proposal(session, proposal, proposal.offering_id)


def offerings_for(session: Session, proposals: Iterable[Proposal]) -> dict[UUID, Campaign]:
    """The offerings these proposals are bound to, by id, in one query.

    A caller handling many proposals passes this to read_with_offering and effective_review_gate: the session's
    identity map is weak, so session.get would load a shared offering again for every proposal, and against a remote
    database each load is a round trip.
    """
    ids = {proposal.offering_id for proposal in proposals if proposal.offering_id is not None}
    if not ids:
        return {}
    return {campaign.id: campaign for campaign in session.exec(select(Campaign).where(Campaign.id.in_(ids))).all()}


def effective_review_gate(session: Session, proposal: Proposal,
                          offerings_by_id: Mapping[UUID, Campaign] | None = None) -> bool:
    """The proposal's own gate if set, else its offering's default, else off."""
    if proposal.review_gate is not None:
        return proposal.review_gate
    campaign = _offering(session, proposal, offerings_by_id)
    if campaign is not None:
        return bool(campaign.review_gate_default)
    return False


def read_with_offering(session: Session, proposal: Proposal,
                       offerings_by_id: Mapping[UUID, Campaign] | None = None,
                       commercial: CommercialSettings | None = None):
    """ProposalRead with the offering key, effective review gate and expiration filled in. A caller with many proposals
    passes their organization's commercial settings, so they are not read again for each."""
    from app.schemas.proposal import ProposalRead
    from app.services.commercial import is_expired, open_day_for, own_validity, planned_valid_until, today_for

    read = ProposalRead.model_validate(proposal)
    campaign = _offering(session, proposal, offerings_by_id)
    commercial = commercial or get_org_settings(session, proposal).commercial
    dated = not own_validity(proposal)
    return read.model_copy(update={
        "planned_valid_until": planned_valid_until(commercial, proposal, today=today_for(commercial)) if dated else None,
        "expired": dated and is_expired(proposal, open_day=open_day_for(commercial)),
        "offering_key": campaign.offering_key if campaign else None,
        "effective_review_gate": effective_review_gate(session, proposal, offerings_by_id),
    })


def read_many_with_offering(session: Session, proposals: list[Proposal]) -> list:
    """read_with_offering for a list, loading the offerings and each organization's settings once."""
    preloaded = offerings_for(session, proposals)
    commercial: dict[UUID | None, CommercialSettings] = {}
    for proposal in proposals:
        if proposal.organization_id not in commercial:
            commercial[proposal.organization_id] = get_org_settings(session, proposal).commercial
    return [read_with_offering(session, proposal, preloaded, commercial[proposal.organization_id]) for proposal in proposals]
