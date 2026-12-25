"""The quote of a proposal: stored lines, terms and the totals the documents print. Internal routes: lines carry
unit_cost, which never reaches a client-facing document."""

import logging
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response

from app.api.deps import SessionDep
from app.core.auth import Caller, granting_person
from app.models.proposal import Proposal
from app.schemas.offers import LineOfferWrite, ProposalOfferWrite
from app.schemas.price_table import PriceTableRead, PriceTableWrite, SuggestedPrices, SuggestPricesRequest
from app.schemas.quote import (
    OfferedItems,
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
from app.schemas.usage import GenerationLimitResponse
from app.services import generation_usage, offers, price_suggest, price_table
from app.services import quote_view as service
from app.services.adversarial.service import review_in_progress
from app.services.engine_pricing import ConflictError

router = APIRouter(prefix="/proposals/{proposal_id}/quote", tags=["quote"])
LOGGER = logging.getLogger("app.quote")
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


def _editable(session, proposal_id: UUID, principal) -> Proposal:
    """A writable proposal with no review in progress (the automatic review or an owner-answer pass; the exports'
    same test). The review packet carries the quote, so a line or terms change mid-review would end the one-time review
    without its master revision."""
    proposal = _writable(session, proposal_id)
    offers.require_person(proposal, principal)
    if review_in_progress(session, proposal_id):
        raise HTTPException(status_code=409, detail=REVIEW_IN_PROGRESS)
    return proposal


@router.get("", response_model=QuoteRead)
def get_quote(proposal_id: UUID, session: SessionDep):
    return service.read_quote(session, _proposal(session, proposal_id))


@router.get("/table", response_model=PriceTableRead)
def get_price_table(proposal_id: UUID, session: SessionDep):
    """Every line a person can change in one place: the lines with hours and the added items."""
    return price_table.read(session, _writable(session, proposal_id))


@router.put("/table", response_model=PriceTableRead)
def put_price_table(proposal_id: UUID, payload: PriceTableWrite, session: SessionDep, principal=Caller):
    """Saves the whole table, or nothing of it. Changed hours reach the draft at once; no model is asked."""
    offers.require_person(_writable(session, proposal_id), principal)
    try:
        return price_table.save(session, price_table.locked(session, proposal_id), payload)
    except ConflictError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:  # a refusal, or payment terms the new total does not fit
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/suggest", response_model=SuggestedPrices, responses={402: {"model": GenerationLimitResponse}})
def suggest_prices(proposal_id: UUID, payload: SuggestPricesRequest, session: SessionDep):
    """Asks the assistant for lines, hours and prices. It saves nothing: a person uses a line and saves the table."""
    proposal = _writable(session, proposal_id)
    try:
        with price_suggest.place(session, proposal):
            return price_suggest.suggest(session, proposal, payload)
    except generation_usage.GenerationLimitReached as exc:
        session.rollback()
        raise HTTPException(status_code=402, detail=exc.detail()) from exc
    except price_suggest.Refusal as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except Exception as exc:  # no answer, or none that can be read: the person loses nothing
        # Only the kind of error: its message can hold the names and prices of the lines.
        LOGGER.warning("price_suggest.failed proposal_id=%s error=%s", proposal_id, type(exc).__name__)
        raise HTTPException(status_code=502, detail=price_suggest.FAILED) from exc


@router.post("/lines", response_model=QuoteLineRead, status_code=201)
def add_line(proposal_id: UUID, payload: QuoteLineCreate, session: SessionDep, principal=Caller):
    proposal = _editable(session, proposal_id, principal)
    try:
        return service.add_line(session, proposal, payload)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# Declared before /lines/{line_id} so "order" is never read as a line id.
@router.put("/lines/order", response_model=QuoteRead)
def reorder_lines(proposal_id: UUID, payload: QuoteOrder, session: SessionDep, principal=Caller):
    proposal = _editable(session, proposal_id, principal)
    try:
        service.reorder(session, proposal, payload.line_ids)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    session.refresh(proposal)
    return service.read_quote(session, proposal)


@router.patch("/lines/{line_id}", response_model=QuoteLineRead)
def update_line(proposal_id: UUID, line_id: UUID, payload: QuoteLineUpdate, session: SessionDep, principal=Caller):
    proposal = _editable(session, proposal_id, principal)
    try:
        return service.update_line(session, proposal, line_id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/lines/{line_id}", status_code=204)
def delete_line(proposal_id: UUID, line_id: UUID, session: SessionDep, principal=Caller) -> Response:
    proposal = _editable(session, proposal_id, principal)
    try:
        service.delete_line(session, proposal, line_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(status_code=204)


@router.put("/terms", response_model=QuoteRead)
def put_terms(proposal_id: UUID, payload: QuoteTerms, session: SessionDep, principal=Caller):
    proposal = _editable(session, proposal_id, principal)
    service.set_terms(session, proposal, payload)
    return service.read_quote(session, proposal)


def _grantable(session, proposal_id: UUID, principal) -> tuple[Proposal, str | None]:
    """The proposal and the name of the person granting. A key, also one made from a person's sign-in, is refused."""
    allowed, name = granting_person(principal)
    if not allowed:
        raise HTTPException(status_code=403, detail=offers.PERSON_ONLY)
    proposal = _editable(session, proposal_id, principal)
    if proposal.status == "accepted":
        raise HTTPException(status_code=409, detail=offers.ACCEPTED_LOCK)
    return proposal, name


@router.put("/offer", response_model=QuoteRead)
def put_offer(proposal_id: UUID, payload: ProposalOfferWrite, session: SessionDep, principal=Caller):
    """The discount on the project and the last day of the whole offer, both at once."""
    proposal, name = _grantable(session, proposal_id, principal)
    try:
        offers.set_project_offer(session, proposal, service.bound_latest_draft(session, proposal), payload, name)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return service.read_quote(session, proposal)


@router.delete("/offer", response_model=QuoteRead)
def delete_offer(proposal_id: UUID, session: SessionDep, principal=Caller):
    """Take the discount and the end date off. Items marked as free stay free."""
    proposal, name = _grantable(session, proposal_id, principal)
    offers.set_project_offer(session, proposal, None, ProposalOfferWrite(), name)
    return service.read_quote(session, proposal)


def _set_line_offer(proposal_id: UUID, line_id: UUID, payload: LineOfferWrite | None, session, principal) -> QuoteRead:
    proposal, name = _grantable(session, proposal_id, principal)
    try:
        line = service.get_line(session, proposal, line_id)
        offers.set_line_offer(session, proposal, service.bound_latest_draft(session, proposal), line, payload, name)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return service.read_quote(session, proposal)


@router.put("/lines/{line_id}/offer", response_model=QuoteRead)
def put_line_offer(proposal_id: UUID, line_id: UUID, payload: LineOfferWrite, session: SessionDep, principal=Caller):
    """Give one item for free."""
    return _set_line_offer(proposal_id, line_id, payload, session, principal)


@router.delete("/lines/{line_id}/offer", response_model=QuoteRead)
def delete_line_offer(proposal_id: UUID, line_id: UUID, session: SessionDep, principal=Caller):
    """The item is no longer free: its normal price is back."""
    return _set_line_offer(proposal_id, line_id, None, session, principal)


@router.get("/offering-items", response_model=OfferedItems)
def get_offered_items(proposal_id: UUID, session: SessionDep):
    """The price items of the proposal's service that are not on its quote: "Add this service's 3 price items?"."""
    return service.offered_items(session, _proposal(session, proposal_id))


@router.post("/apply-offering", response_model=QuoteRead)
def apply_offering(proposal_id: UUID, session: SessionDep, principal=Caller):
    proposal = _editable(session, proposal_id, principal)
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
    if reason in service.CLIENT_REASONS:
        raise HTTPException(status_code=422, detail="Only an export or a sent proposal is recorded as the client's copy.")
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
