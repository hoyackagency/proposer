"""How a proposal's prices are made (by the hour, typed or hidden), and the low and high of its hours."""

from uuid import UUID

from fastapi import APIRouter, HTTPException

from app.api.deps import PersonIfOffered, SessionDep
from app.models.proposal import Proposal
from app.schemas.estimates import EstimateRead, HoursRangeUpdate, PriceChoice
from app.services import write_jobs
from app.services.adversarial.service import review_in_progress
from app.services.engine_pricing import ConflictError
from app.services.estimates import choice as service

router = APIRouter(prefix="/proposals/{proposal_id}/estimate", tags=["estimate"])


def _proposal(session, proposal_id: UUID) -> Proposal:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return proposal


@router.get("", response_model=EstimateRead)
def get_estimate(proposal_id: UUID, session: SessionDep):
    return service.read(session, _proposal(session, proposal_id))


@router.put("/prices", dependencies=[PersonIfOffered], response_model=EstimateRead)
def choose_prices(proposal_id: UUID, payload: PriceChoice, session: SessionDep):
    proposal = _proposal(session, proposal_id)
    if review_in_progress(session, proposal_id) or write_jobs.job_active(session, proposal_id) or write_jobs.writer_running(session, proposal_id):
        raise HTTPException(status_code=409, detail=service.BUSY)
    try:
        return service.choose(session, proposal, payload)
    except ConflictError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.Refused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/range", dependencies=[PersonIfOffered], response_model=EstimateRead)
def save_range(proposal_id: UUID, payload: HoursRangeUpdate, session: SessionDep):
    try:
        return service.save_range(session, _proposal(session, proposal_id), payload)
    except service.Refused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
