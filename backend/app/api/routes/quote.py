"""The quote of a proposal: stored lines, terms and the totals the documents print. Internal routes: lines carry
unit_cost, which never reaches a client-facing document."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Response

from app.api.deps import SessionDep
from app.models.proposal import Proposal
from app.schemas.quote import (
    QuoteLineCreate,
    QuoteLineRead,
    QuoteLineUpdate,
    QuoteOrder,
    QuoteRead,
    QuoteTerms,
    QuoteVersionCreate,
    QuoteVersionRead,
    QuoteVersionSummary,
)
from app.services import quote_view as service
from app.services.adversarial.service import review_in_progress

router = APIRouter(prefix="/proposals/{proposal_id}/quote", tags=["quote"])
REVIEW_IN_PROGRESS = "a review is in progress; change quote lines or terms after it finishes"


def _proposal(session, proposal_id: UUID) -> Proposal:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return proposal


def _writable(session, proposal_id: UUID) -> Proposal:
    """A proposal whose quote may be edited: gov proposals have no quote lines (ruling R2)."""
    proposal = _proposal(session, proposal_id)
    try:
        service.require_standard(proposal)
    except service.NotStandardProposal as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return proposal


def _editable(session, proposal_id: UUID) -> Proposal:
    """A writable proposal with no review in progress (the automatic review or an owner-answer pass; the exports'
    same test). The review packet carries the quote, so a line or terms change mid-review would end the one-time review
    without its master revision."""
    proposal = _writable(session, proposal_id)
    if review_in_progress(session, proposal_id):
        raise HTTPException(status_code=409, detail=REVIEW_IN_PROGRESS)
    return proposal


@router.get("", response_model=QuoteRead)
def get_quote(proposal_id: UUID, session: SessionDep):
    return service.read_quote(session, _proposal(session, proposal_id))


@router.post("/lines", response_model=QuoteLineRead, status_code=201)
def add_line(proposal_id: UUID, payload: QuoteLineCreate, session: SessionDep):
    proposal = _editable(session, proposal_id)
    try:
        return service.add_line(session, proposal, payload)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# Declared before /lines/{line_id} so "order" is never read as a line id.
@router.put("/lines/order", response_model=QuoteRead)
def reorder_lines(proposal_id: UUID, payload: QuoteOrder, session: SessionDep):
    proposal = _editable(session, proposal_id)
    try:
        service.reorder(session, proposal, payload.line_ids)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    session.refresh(proposal)
    return service.read_quote(session, proposal)


@router.patch("/lines/{line_id}", response_model=QuoteLineRead)
def update_line(proposal_id: UUID, line_id: UUID, payload: QuoteLineUpdate, session: SessionDep):
    proposal = _editable(session, proposal_id)
    try:
        return service.update_line(session, proposal, line_id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/lines/{line_id}", status_code=204)
def delete_line(proposal_id: UUID, line_id: UUID, session: SessionDep) -> Response:
    proposal = _editable(session, proposal_id)
    try:
        service.delete_line(session, proposal, line_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(status_code=204)


@router.put("/terms", response_model=QuoteRead)
def put_terms(proposal_id: UUID, payload: QuoteTerms, session: SessionDep):
    proposal = _editable(session, proposal_id)
    service.set_terms(session, proposal, payload)
    return service.read_quote(session, proposal)


@router.post("/apply-offering", response_model=QuoteRead)
def apply_offering(proposal_id: UUID, session: SessionDep):
    proposal = _editable(session, proposal_id)
    try:
        service.apply_offering(session, proposal)
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    session.refresh(proposal)
    return service.read_quote(session, proposal)


@router.post("/versions", response_model=QuoteVersionRead, status_code=201)
def freeze_quote(proposal_id: UUID, session: SessionDep, payload: QuoteVersionCreate | None = None):
    proposal = _writable(session, proposal_id)
    reason = payload.reason if payload is not None else "manual"
    return service.freeze(session, proposal, service.bound_latest_draft(session, proposal), reason=reason)


@router.get("/versions", response_model=list[QuoteVersionSummary])
def list_versions(proposal_id: UUID, session: SessionDep):
    proposal = _proposal(session, proposal_id)
    if proposal.proposal_template != "default":
        return []
    return service.list_versions(session, proposal)


@router.get("/versions/{number}", response_model=QuoteVersionRead)
def get_version(proposal_id: UUID, number: int, session: SessionDep):
    proposal = _proposal(session, proposal_id)
    try:
        return service.get_version(session, proposal, number)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
