"""How a proposal's prices are made (by the hour, typed or hidden), and the low and high of its hours."""

from uuid import UUID

from fastapi import APIRouter, HTTPException

from app.api.deps import PersonIfOffered, SessionDep
from app.models.proposal import Proposal
from app.schemas.estimates import EstimateRead, HoursRangeUpdate, InvoiceDaysUpdate, MethodEstimateRead, MethodEstimateWrite, PriceChoice, StartDateUpdate
from app.services import write_jobs
from app.services.adversarial.service import review_in_progress
from app.services.engine_pricing import ConflictError
from app.services.estimates import choice as service, methods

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


@router.put("/start", dependencies=[PersonIfOffered], response_model=EstimateRead)
def save_start_date(proposal_id: UUID, payload: StartDateUpdate, session: SessionDep):
    """The day the work would start. With one, dates print in place of weeks."""
    try:
        return service.save_start_date(session, _free(session, proposal_id), payload.start_date)
    except service.Refused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/invoice-days", dependencies=[PersonIfOffered], response_model=EstimateRead)
def save_invoice_days(proposal_id: UUID, payload: InvoiceDaysUpdate, session: SessionDep):
    """When this proposal's monthly invoices go out. Every page and graph reads the choice when it is made."""
    try:
        return service.save_invoice_days(session, _free(session, proposal_id), payload.invoice_days)
    except service.Refused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/method", response_model=MethodEstimateRead | None)
def get_method_estimate(proposal_id: UUID, session: SessionDep):
    """The estimate the price comes from, or a planned proposal's tasks and points; null when there is neither."""
    return methods.read(session, _proposal(session, proposal_id))


@router.post("/method/preview", response_model=MethodEstimateRead)
def preview_method_estimate(proposal_id: UUID, payload: MethodEstimateWrite, session: SessionDep):
    """Calculates and saves nothing."""
    proposal = _proposal(session, proposal_id)
    try:
        return methods.preview(payload.method, payload.items, methods._live_rate(session, proposal), methods.pricing_method_of(session, proposal))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _free(session, proposal_id: UUID) -> Proposal:
    proposal = _proposal(session, proposal_id)
    if review_in_progress(session, proposal_id) or write_jobs.job_active(session, proposal_id) or write_jobs.writer_running(session, proposal_id):
        raise HTTPException(status_code=409, detail=service.BUSY)
    return proposal


@router.put("/method", dependencies=[PersonIfOffered], response_model=MethodEstimateRead)
def use_method_estimate(proposal_id: UUID, payload: MethodEstimateWrite, session: SessionDep):
    """Saves the estimate and puts its hours and price into the draft."""
    proposal = _free(session, proposal_id)
    try:
        methods.use(session, proposal, payload)
    except ConflictError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.Refused as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return methods.read(session, proposal)


@router.delete("/method", dependencies=[PersonIfOffered], response_model=EstimateRead)
def stop_method_estimate(proposal_id: UUID, session: SessionDep):
    proposal = _free(session, proposal_id)
    try:
        methods.stop(session, proposal)
    except ConflictError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return service.read(session, proposal)
