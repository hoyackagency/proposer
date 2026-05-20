from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import Campaign
from app.schemas.campaign import CampaignCreate, CampaignRead, CampaignUpdate

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


@router.post("", response_model=CampaignRead)
def create_campaign(payload: CampaignCreate, session: SessionDep) -> Campaign:
    campaign = Campaign.model_validate(payload)
    session.add(campaign)
    session.commit()
    session.refresh(campaign)
    return campaign


@router.get("", response_model=list[CampaignRead])
def list_campaigns(session: SessionDep) -> list[Campaign]:
    return list(session.exec(select(Campaign).order_by(Campaign.name)).all())


@router.patch("/{campaign_id}", response_model=CampaignRead)
def update_campaign(campaign_id: UUID, payload: CampaignUpdate, session: SessionDep) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(campaign, key, value)
    campaign.updated_at = datetime.now(timezone.utc)
    session.add(campaign)
    session.commit()
    session.refresh(campaign)
    return campaign
