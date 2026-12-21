"""Offerings: a line of business is a Campaign row with kind="offering" plus a validated profile.

The profile is stored in the campaign's offering columns (match_criteria_json, planning_json, structure_json,
review_gate_default, offering_key). Only this service writes them; the generic /campaigns routes refuse them.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import UUID

from sqlmodel import Session, select

from app.core.tenancy import organization_of
from app.models import Campaign
from app.schemas.offering import (
    OfferingCreate,
    OfferingMatchCriteria,
    OfferingPlanning,
    OfferingProfile,
    OfferingStructure,
    OfferingUpdate,
)

from app.services.creation_defaults import campaign_billing_rate
from app.services.planning_documents import templates

OFFERING_KIND = "offering"


class DuplicateOfferingKey(ValueError):
    """An offering with this key already exists."""


def _profile_columns(profile: OfferingProfile) -> dict:
    return {
        "offering_key": profile.key,
        "match_criteria_json": profile.match_criteria.model_dump_json(),
        "planning_json": profile.planning.model_dump_json(),
        "structure_json": profile.structure.model_dump_json() if profile.structure else "{}",
        "review_gate_default": profile.review_gate_default,
    }


def list_offerings(session: Session, *, include_inactive: bool = False) -> list[Campaign]:
    query = select(Campaign).where(Campaign.kind == OFFERING_KIND).order_by(Campaign.name)
    if not include_inactive:
        query = query.where(Campaign.is_active == True)  # noqa: E712 - SQL comparison
    return list(session.exec(query).all())


def get_offering(session: Session, key: str) -> Campaign:
    campaign = session.exec(
        select(Campaign).where(Campaign.kind == OFFERING_KIND, Campaign.offering_key == key)
    ).first()
    if campaign is None:
        raise LookupError(f"Offering {key!r} not found")
    return campaign


def create_offering(session: Session, data: OfferingCreate) -> Campaign:
    templates.resolve(session, organization_of(session), data.profile.planning.document_profile)
    key = data.profile.key
    if session.exec(select(Campaign).where(Campaign.offering_key == key)).first() is not None:
        raise DuplicateOfferingKey(f"Offering {key!r} already exists")
    fields = data.model_dump(exclude={"profile", "default_contract_ids"})
    fields["default_billing_rate"] = campaign_billing_rate(session, data)
    contracts = _default_contracts_json(session, data.default_contract_ids)
    campaign = Campaign(**fields, kind=OFFERING_KIND, **_profile_columns(data.profile),
                        default_contract_ids_json=contracts)
    session.add(campaign)
    session.commit()
    session.refresh(campaign)
    return campaign


def update_offering(session: Session, key: str, data: OfferingUpdate) -> Campaign:
    campaign = get_offering(session, key)
    changes = data.model_dump(exclude_unset=True, exclude={"profile", "default_contract_ids"})
    if data.profile is not None:
        if data.profile.key != key:
            raise ValueError("An offering's key cannot be changed")
        profile = data.profile.planning.document_profile
        if profile != offering_profile(campaign).planning.document_profile:
            templates.resolve(session, campaign.organization_id, profile)
        changes.update(_profile_columns(data.profile))
    if "default_contract_ids" in data.model_fields_set:
        changes["default_contract_ids_json"] = _default_contracts_json(
            session, data.default_contract_ids, current=default_contract_ids(campaign))
    for name, value in changes.items():
        setattr(campaign, name, value)
    campaign.updated_at = datetime.now(timezone.utc)
    session.add(campaign)
    session.commit()
    session.refresh(campaign)
    return campaign


def default_contract_ids(campaign: Campaign) -> list[UUID] | None:
    """The offering's default contracts in order; None when it follows the workspace."""
    from app.services.proposal_contracts import offering_contract_ids

    return offering_contract_ids(campaign)


def _default_contracts_json(session: Session, ids: list[UUID] | None, *, current: list[UUID] | None = None) -> str | None:
    """The stored form of an offering's default contracts, validated like a proposal's list: the workspace's own
    contracts, none twice, at most 20, none archived unless already on this offering's list (a 422 on
    default_contract_ids). None stays None (follow the workspace)."""
    if ids is None:
        return None
    from app.core.tenancy import organization_of
    from app.services.proposal_contracts import checked_contracts

    chosen = checked_contracts(session, organization_of(session), ids, field="default_contract_ids",
                               allowed_archived=set(current or ()))
    return json.dumps([str(contract.id) for contract in chosen])


def offering_profile(campaign: Campaign) -> OfferingProfile:
    structure = json.loads(campaign.structure_json or "{}")
    return OfferingProfile(
        key=campaign.offering_key or "",
        match_criteria=OfferingMatchCriteria.model_validate(json.loads(campaign.match_criteria_json or "{}")),
        planning=OfferingPlanning.model_validate(json.loads(campaign.planning_json or "{}")),
        structure=OfferingStructure.model_validate(structure) if structure else None,
        review_gate_default=campaign.review_gate_default,
    )
