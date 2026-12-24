from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlmodel import select

from app.api.deps import PersonIfOffered, SessionDep
from app.models import PricingModel, Proposal
from app.schemas.planning import PlanningProposalPricingRequest
from app.schemas.pricing import LaborValuePricingRequest, PricingRead, TAndMPricingRequest
from app.services.estimates.store import prices
from app.services.pricing.planning import PlanningPricingError, PlanningSettingsError
from app.services.pricing_service import create_labor_value_pricing, create_planning_pricing, create_t_and_m_pricing

router = APIRouter(prefix="/proposals/{proposal_id}/pricing", tags=["pricing"])


@router.post("/t-and-m", dependencies=[PersonIfOffered], response_model=PricingRead)
def t_and_m(proposal_id: UUID, payload: TAndMPricingRequest, session: SessionDep) -> PricingModel:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        return create_t_and_m_pricing(session, proposal_id, payload)
    except PlanningPricingError as exc:  # BillingRateMissing
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/labor-value", dependencies=[PersonIfOffered], response_model=PricingRead)
def labor_value(proposal_id: UUID, payload: LaborValuePricingRequest, session: SessionDep) -> PricingModel:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return create_labor_value_pricing(session, proposal_id, payload)


@router.post("/planning", dependencies=[PersonIfOffered], response_model=PricingRead)
def planning(proposal_id: UUID, payload: PlanningProposalPricingRequest, session: SessionDep) -> PricingModel:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    try:
        return create_planning_pricing(session, proposal, payload)
    except PlanningSettingsError as exc:
        raise HTTPException(status_code=500, detail=f"planning settings are invalid: {exc}") from exc
    except PlanningPricingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/lost-opportunity", dependencies=[PersonIfOffered])
def lost_opportunity(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {"status": "deferred", "message": "Lost opportunity pricing is specified and queued for the next calculator pass."}


@router.post("/revenue-enablement", dependencies=[PersonIfOffered])
def revenue_enablement(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {"status": "deferred", "message": "Revenue enablement pricing is specified and queued for the next calculator pass."}


@router.post("/risk-reduction", dependencies=[PersonIfOffered])
def risk_reduction(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {"status": "deferred", "message": "Risk reduction pricing is specified and queued for the next calculator pass."}


@router.post("/strategic-data-value", dependencies=[PersonIfOffered])
def strategic_data_value(proposal_id: UUID, session: SessionDep) -> dict:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {"status": "deferred", "message": "Strategic data value pricing is specified and queued for the next calculator pass."}


@router.get("", response_model=list[PricingRead])
def list_pricing(proposal_id: UUID, session: SessionDep) -> list[PricingModel]:
    return list(session.exec(prices(select(PricingModel).where(PricingModel.proposal_id == proposal_id))).all())
