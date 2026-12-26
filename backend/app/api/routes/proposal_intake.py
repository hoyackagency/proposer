"""A new proposal from what a person has: one press reads it, makes the proposal and starts the writing (17-47)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from northstar_auth import Principal
from sqlalchemy.exc import IntegrityError

from app.api import body_limit
from app.api.deps import SessionDep
from app.core.auth import Caller
from app.core.tenancy import organization_of
from app.models import Proposal
from app.schemas.proposal_intake import IntakeChange, IntakeRead
from app.schemas.usage import GenerationLimitResponse
from app.services import generation_usage, offers, proposal_intake, runtime_resolver

router = APIRouter(prefix="/proposals", tags=["proposals"])


@router.post("/intake", response_model=IntakeRead, status_code=201, responses={402: {"model": GenerationLimitResponse}})
def start_from_what_you_have(request: Request, session: SessionDep,
                             request_id: Annotated[UUID, Form(description="One for each press. The same one again answers "
                                                                          "with the same proposal.")],
                             text: Annotated[str, Form()] = "",
                             files: Annotated[list[UploadFile] | None, File()] = None,
                             website: Annotated[str, Form(max_length=2_048, description="The client's website.")] = "",
                             client_id: Annotated[UUID | None, Form()] = None,
                             service_key: Annotated[str | None, Form(max_length=120)] = None,
                             brief: Annotated[str, Form(description="A brief that the client filled in, as text.")] = "",
                             brief_name: Annotated[str, Form(max_length=200)] = "",
                             write: Annotated[bool, Form(description="Start the writing by itself.")] = False,
                             principal: Principal | None = Caller) -> IntakeRead:
    """Reads what was given in one go (10 to 30 seconds), finds or saves the client and makes the proposal with its
    sources, its service and the answers, all or nothing. With `write` the writing starts, unless a question is open."""
    if session.info.get("private_only"):
        raise HTTPException(403, "A private draft is made from the form.")
    proposal_id = proposal_intake.proposal_id_for(session, principal, request_id)
    try:
        # A press that waits for the same one holds no upload slot and no place among the intakes meanwhile: it takes them
        # again only to read itself.
        with proposal_intake.once(proposal_id, waiting=lambda: body_limit.waits(request.scope), workspace=organization_of(session)):
            proposal = session.get(Proposal, proposal_id)
            if proposal is not None:  # the same press again: what is there is said, and nothing is started from here
                return proposal_intake.view(session, proposal)
            proposal_intake.choice(session, client_id, service_key)  # before anything is read: a wrong one costs no reading
            with proposal_intake.reading_now(session):  # the workspace's own two, before anything is read
                session.rollback()  # reading files and a website takes a while, and needs no database
                body_limit.files_to_read(request.scope)
                try:
                    # One file at a time is in memory, and the upload slot is held until all of them are parsed.
                    material = proposal_intake.gather(
                        text=text, brief=brief, brief_name=brief_name, address=website,
                        files=[(file.filename or "document", file.file.read) for file in files or []])
                finally:
                    body_limit.files_read(request.scope)
                with runtime_resolver.bind_caller(request):
                    found = proposal_intake.read(session, material, principal)
                try:
                    proposal = proposal_intake.make(session, proposal_id, material, found, client_id=client_id,
                                                    service_key=service_key, write=write)
                except IntegrityError:  # the same request was answered elsewhere in the meantime
                    session.rollback()
                    proposal = session.get(Proposal, proposal_id)
                    if proposal is None:
                        raise
                    return proposal_intake.view(session, proposal)
                proposal_intake.start_writing(session, proposal, pressed=write)
                return proposal_intake.view(session, proposal)
    except generation_usage.GenerationLimitReached as exc:
        session.rollback()
        raise HTTPException(402, detail=exc.detail()) from exc
    except LookupError as exc:
        session.rollback()
        raise HTTPException(404, str(exc)) from None
    except proposal_intake.Busy as exc:
        session.rollback()
        raise HTTPException(429, str(exc), headers={"Retry-After": "10"}) from None
    except proposal_intake.Refused as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from None


@router.post("/{proposal_id}/intake", response_model=IntakeRead)
def answer_or_correct(proposal_id: UUID, payload: IntakeChange, session: SessionDep,
                      principal: Principal | None = Caller) -> IntakeRead:
    """Answers the one open question, or corrects what was read. The writing starts when it was asked for and nothing is
    open any more."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(404, "Proposal not found")
    offers.require_person(proposal, principal)
    try:
        proposal_intake.change(session, proposal, payload)
        proposal_intake.start_writing(session, proposal, pressed=payload.write)
    except LookupError as exc:
        session.rollback()
        raise HTTPException(404, str(exc)) from None
    except proposal_intake.Locked as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from None
    except proposal_intake.Refused as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from None
    return proposal_intake.view(session, proposal)
