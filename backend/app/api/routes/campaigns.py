import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import Campaign, OfferingCommercial, OfferingVersion, Proposal
from app.schemas.campaign import CampaignCreate, CampaignRead, CampaignUpdate

from app.services.offer_templates import Refusal, lifecycle
from app.services.creation_defaults import MissingCampaignRate, campaign_billing_rate

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


@router.post("", response_model=CampaignRead)
def create_campaign(payload: CampaignCreate, session: SessionDep) -> Campaign:
    try:
        rate = campaign_billing_rate(session, payload)
    except MissingCampaignRate as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    campaign = Campaign.model_validate(payload, update={"default_billing_rate": rate})
    session.add(campaign)
    session.commit()
    session.refresh(campaign)
    return campaign


@router.get("", response_model=list[CampaignRead])
def list_campaigns(session: SessionDep) -> list[Campaign]:
    return list(session.exec(select(Campaign).order_by(Campaign.name)).all())


@router.get("/{campaign_id}", response_model=CampaignRead)
def get_campaign(campaign_id: UUID, session: SessionDep) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return campaign


@router.patch("/{campaign_id}", response_model=CampaignRead)
def update_campaign(campaign_id: UUID, payload: CampaignUpdate, session: SessionDep) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if payload.is_active is True:
        lifecycle.refuse_activation(session, campaign)
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(campaign, key, value)
    campaign.updated_at = datetime.now(timezone.utc)
    session.add(campaign)
    session.commit()
    session.refresh(campaign)
    return campaign


@router.delete("/{campaign_id}")
def delete_campaign(campaign_id: UUID, session: SessionDep) -> dict:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    in_use = _count_proposals_using_campaign(session, campaign_id)
    if in_use:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Campaign is in use by {in_use} proposal(s). "
                "Detach it from those proposals or deactivate it instead of deleting."
            ),
        )
    if session.exec(select(OfferingCommercial.id).where(OfferingCommercial.offering_id == campaign_id)).first() is not None \
            or session.exec(select(OfferingVersion.id).where(OfferingVersion.offering_id == campaign_id)).first() is not None:
        raise Refusal(409, "This offering has a commercial configuration or published versions; archive it instead.",
                      "offering_has_commercial")
    session.delete(campaign)
    session.commit()
    return {"status": "deleted", "campaign_id": str(campaign_id)}


def _count_proposals_using_campaign(session: SessionDep, campaign_id: UUID) -> int:
    target = str(campaign_id)
    count = 0
    for proposal in session.exec(select(Proposal)).all():
        try:
            ids = json.loads(proposal.campaign_ids_json or "[]")
        except json.JSONDecodeError:
            continue
        if isinstance(ids, list) and target in {str(value) for value in ids}:
            count += 1
    return count
