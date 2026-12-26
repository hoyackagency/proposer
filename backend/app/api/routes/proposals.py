import json
import logging
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlmodel import Session, select

from app.api.deps import PersonIfOffered, SessionDep
from app.core.auth import Caller, granting_person
from app.core.tenancy import organization_of
from app.models import GeneratedDocument, Proposal, ProposalSend, QARecord
from app.schemas.defaults_snapshot import SettingsDrift
from app.schemas.proposal import (ProposalContractsRead, ProposalContractsWrite, ProposalCreate,
                                  ProposalPageRead, ProposalRead, ProposalUpdate, ValidityChoice)
from app.schemas.qa import QARecordCreate, QARecordRead
from app.services.adversarial.service import delivery_guard
from app.services.commercial import apply_support_default, earliest_open_day, is_expired
from app.services.creation_defaults import CREATION_DEFAULT_FIELDS, apply_creation_defaults, sent_fields
from app.services.company_profile import get_profile
from app.services.document_storage import files_to_remove, remove
from app.services.draft_uses import draft_uses
from app.services.msa_template_service import resolve_msa_path
from app.services.offering_binding import (PLANNING_FIELDS, bind_offering, read_many_with_offering, read_with_offering,
                                           resolve_offering)
from app.services import contract_library, defaults_snapshot, proposal_contracts, proposal_intake, proposal_sources, quote, quote_view
from app.services.import_service import strip_nul_bytes
from app.services import offers
from app.services.offers import SENT_LOCK, is_draft
from app.services.planning_documents import templates
from app.services.proposal_service import proposal_detail
from app.services.settings_store import organization_for

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/proposals", tags=["proposals"])
SCOPE_SOURCE_TITLE = "Scope of work"


def _validate_document_profile(session, organization_id, key: str | None) -> None:
    if key is not None:
        try:
            templates.resolve(session, organization_id, key)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("", response_model=ProposalRead)
def create_proposal(payload: ProposalCreate, session: SessionDep) -> ProposalRead:
    _validate_document_profile(session, organization_of(session), payload.document_profile)
    sent = sent_fields(payload, (*CREATION_DEFAULT_FIELDS, "planning_document_kinds"))
    if session.info.get("private_only"):
        if payload.proposal_template not in (None, "default"):
            raise HTTPException(422, "Private drafts use the marketplace proposal template")
        payload = payload.model_copy(update={"msa_template": "none", "upwork_safe": True, "gov_attach_msa": False,
                                             "prepared_by": "Applicant", "include_visuals": False,
                                             "proposal_template": "default"})
        sent |= {"msa_template", "upwork_safe", "include_visuals", "proposal_template"}
    offering = None
    if payload.offering_key is not None:
        offering = _resolve_offering_or_422(session, payload.offering_key)  # before anything is written
    scope = strip_nul_bytes(payload.scope or "").strip()  # blank means no scope
    unset = {name for name in CREATION_DEFAULT_FIELDS if getattr(payload, name, None) is None}
    proposal = Proposal.model_validate(
        payload.model_dump(exclude={"bid_context", "planning_document_kinds", "offering_key", "scope", "contract_ids"}
                           | unset)
    )
    proposal.bid_context_json = payload.bid_context.model_dump_json()
    proposal.planning_document_kinds_json = json.dumps(payload.planning_document_kinds)
    apply_creation_defaults(session, proposal, sent=sent)
    contracts = _creation_contracts(session, proposal, sent, payload.contract_ids, offering)
    apply_support_default(session, proposal, sent="support_annual_percent" in payload.model_fields_set)
    defaults_snapshot.stamp_new_proposal(session, proposal)
    session.add(proposal)
    # One transaction: the proposal, its contracts (rows added after the proposal is flushed) and its selected "Scope
    # of work" note (which makes it source-backed).
    session.flush()
    proposal_contracts.seed_contracts(session, proposal, contracts)
    if scope:
        proposal_sources.add_note(session, proposal.id, SCOPE_SOURCE_TITLE, scope, commit=False)
    session.commit()
    session.refresh(proposal)
    if payload.offering_key is not None:
        if proposal.proposal_template == "default":
            # Added to the session and committed by bind_offering's own commit: one transaction with the binding.
            from app.services.catalog import apply_offering_items

            apply_offering_items(session, proposal, resolve_offering(session, payload.offering_key))
        proposal = bind_offering(session, proposal, payload.offering_key, explicit=_explicit(payload))
    return read_with_offering(session, proposal)


@router.get("", response_model=list[ProposalRead])
def list_proposals(
    session: SessionDep,
    client_id: UUID | None = Query(None),
    q: str | None = Query(None, description="case-insensitive match on the title, project name or client name"),
    limit: int | None = Query(None, ge=1, le=1000, description="at most this many, newest first; omit for all"),
    offset: int = Query(0, ge=0),
) -> list[ProposalRead]:
    statement = select(Proposal).order_by(Proposal.created_at.desc())
    if client_id is not None:
        statement = statement.where(Proposal.client_id == client_id)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        from app.models import Client

        by_client = select(Client.id).where(Client.company_name.ilike(pattern) | Client.legal_name.ilike(pattern))
        statement = statement.where(
            Proposal.title.ilike(pattern) | Proposal.project_name.ilike(pattern) | Proposal.client_id.in_(by_client)
        )
    statement = statement.offset(offset)
    if limit is not None:
        statement = statement.limit(limit)
    return read_many_with_offering(session, list(session.exec(statement).all()))


@router.get("/{proposal_id}", response_model=ProposalPageRead)
def get_proposal(proposal_id: UUID, session: SessionDep) -> dict:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    detail = proposal_detail(session, proposal)
    extra = read_with_offering(session, proposal)
    return {**detail, "offering_key": extra.offering_key, "effective_review_gate": extra.effective_review_gate,
            "planned_valid_until": extra.planned_valid_until, "expired": extra.expired,
            "draft_uses": draft_uses(session, proposal), "intake": proposal_intake.view(session, proposal)}


@router.get("/{proposal_id}/settings-drift", response_model=SettingsDrift)
def settings_drift(proposal_id: UUID, session: SessionDep) -> SettingsDrift:
    """Which organization defaults changed since the proposal's current draft was written (the redraft warning)."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return defaults_snapshot.drift(session, proposal)


@router.get("/{proposal_id}/msa-fields")
def get_msa_fields(proposal_id: UUID, session: SessionDep) -> dict:
    """How the attached MSA will be filled: values for every placeholder and the ones still missing. With a contract
    list, the first included MSA answers; without one, the single file msa_template names (library text first)."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    msa = next((entry for entry in proposal_contracts.included_contracts(session, proposal) if entry.kind == "msa"),
               None)
    if msa is None:
        return {"template": None, "binds_schedules": False, "values": {}, "missing": [], "placeholders": []}
    values, gaps = proposal_contracts.field_context(session, proposal)
    return {"template": msa.filename, **proposal_contracts.fields_for(msa.body, values, gaps)}


@router.get("/{proposal_id}/contracts", response_model=ProposalContractsRead)
def get_proposal_contracts(proposal_id: UUID, session: SessionDep) -> ProposalContractsRead:
    """The contracts the proposal includes, in order, with each one's version state and unfilled placeholders."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return proposal_contracts.read(session, proposal)


@router.put("/{proposal_id}/contracts", response_model=ProposalContractsRead)
def put_proposal_contracts(proposal_id: UUID, payload: ProposalContractsWrite,
                           session: SessionDep) -> ProposalContractsRead:
    """Replace the proposal's contracts with this ordered list (any number up to 20; [] includes none). Kept contracts
    keep the text a saved export froze unless named in `refresh`. msa_template follows the first MSA."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    proposal_contracts.set_contracts(session, proposal, payload.contract_ids, payload.refresh)
    session.commit()
    session.refresh(proposal)
    return proposal_contracts.read(session, proposal)


SHOWN_FIELDS = ("include_charts", "include_glance", "include_visuals")


def _refuse_sent_change(proposal: Proposal, data: dict) -> None:
    """409 for a changed switch on a proposal that was sent. The same value passes (an older app may send them all), and
    so does a change that comes with the move back to Draft."""
    if is_draft(proposal) or data.get("status") == "draft":
        return
    if any(name in data and data[name] != getattr(proposal, name) for name in SHOWN_FIELDS):
        raise HTTPException(409, SENT_LOCK)


def _validity_columns(session, proposal: Proposal, choice: ValidityChoice, *, upwork_safe: bool) -> dict:
    """The columns a changed validity sets; {} when it is the one the proposal has. Going back to the default clears
    the date, and so does the default chosen again once its date has passed: the next saved export sets a new one.
    `upwork_safe` is the mark as this request leaves it."""
    over = choice.mode == "default" and is_expired(proposal, open_day=earliest_open_day(session, proposal))
    if choice.mode == proposal.validity_mode and not over and (choice.mode != "date" or choice.until == proposal.valid_until):
        return {}
    try:
        delivery_guard(session, proposal.id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if choice.mode == "date":
        if upwork_safe or proposal.membership_id is not None:
            raise HTTPException(422, "A marketplace proposal does not state an expiration date.")
        if choice.until < earliest_open_day(session, proposal):
            raise HTTPException(422, "Choose today or a later date.")
        try:
            offers.refuse_date_before_offer(proposal, choice.until)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return {"validity_mode": choice.mode, "valid_until": choice.until}


# What decides the price, or what the client accepted. The campaigns carry the service and its way of charging.
PERSON_FIELDS = {"status", "acceptance", "proposal_template", "pricing_method", "billing_rate_override", "payment_terms",
                 "support_annual_percent", "offering_key", "campaign_ids_json", "bidding_methodology", "max_block_hours"}


def _settle_acceptance(session, proposal: Proposal, payload: ProposalUpdate, status_before: str, principal) -> bool:
    """Record how the client accepted, with the price that holds; forget it when the proposal is no longer accepted.
    True when the quote has to be frozen again for it. 409 with a code when a person has to answer first. The version
    saved with an earlier acceptance stays in the history."""
    person, name = granting_person(principal)
    if proposal.status != "accepted":
        if payload.acceptance is not None:
            raise HTTPException(422, "Mark the proposal as accepted to record how the client accepted.")
        proposal.acceptance_json = None
        return False
    if status_before == "accepted" and payload.acceptance is None:
        return False
    with session.no_autoflush:
        try:
            offers.accept(session, proposal, payload.acceptance, recorder=name, person=person)
        except (offers.OfferRefused, ValueError, PermissionError):
            session.rollback()
            raise
    return True


@router.patch("/{proposal_id}", response_model=ProposalRead, responses={409: {"description": (
    "The change cannot be made now. With the code acceptance_needs_price: the offer had ended, so say when the client "
    "accepted and which price holds. With acceptance_offer_changed: the offer changed after the last copy, so say which one "
    "the client accepted (quote_version or current_offer). With acceptance_version_differs: that copy had other items, "
    "prices or text.")}})
def update_proposal(proposal_id: UUID, payload: ProposalUpdate, session: SessionDep, principal=Caller) -> ProposalRead:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if payload.model_fields_set & PERSON_FIELDS:
        offers.require_person(proposal, principal)
    data = payload.model_dump(exclude_unset=True)
    contract_ids = data.pop("contract_ids", None)
    if contract_ids:
        proposal_contracts.refuse_private(session, proposal)
    if proposal.membership_id is not None:
        invariant = {"msa_template": "none", "upwork_safe": True, "gov_attach_msa": False,
                     "include_visuals": False, "proposal_template": "default"}
        if any(key in data and data[key] != value for key, value in invariant.items()):
            raise HTTPException(422, "Private drafts use the marketplace proposal template")
    data.pop("validity", None)
    data.pop("acceptance", None)
    if payload.validity is not None:
        mark = data.get("upwork_safe")
        data.update(_validity_columns(session, proposal, payload.validity,
                                      upwork_safe=proposal.upwork_safe if mark is None else mark))
    offering_key = data.pop("offering_key", None)
    if offering_key is not None:
        _resolve_offering_or_422(session, offering_key)
    non_nullable = (
        "proposal_template", "bid_context", "gov_attach_msa", "include_charts", "include_glance", "include_visuals",
        "document_profile", "planning_document_kinds", "bidding_methodology",
    )
    for key in non_nullable:
        if key in data and data[key] is None:
            raise HTTPException(status_code=422, detail=f"{key} cannot be null")
    _refuse_sent_change(proposal, data)
    if "document_profile" in data and data["document_profile"] != proposal.document_profile:
        _validate_document_profile(session, proposal.organization_id, data["document_profile"])
    if "bid_context" in data:
        data["bid_context_json"] = json.dumps(data.pop("bid_context"))
    if "planning_document_kinds" in data:
        data["planning_document_kinds_json"] = json.dumps(data.pop("planning_document_kinds"))
    if "experience" in data:
        data["experience_json"] = json.dumps(data.pop("experience") or {})
    if "payment_terms" in data:
        terms = data.pop("payment_terms")
        data["payment_terms_json"] = json.dumps(terms) if terms else None
    if "msa_fields" in data:
        data["msa_fields_json"] = json.dumps(data.pop("msa_fields") or {})
    status_before = proposal.status
    freeze_error = None
    if (data.get("status") in ("sent", "accepted") and data["status"] != status_before
            and data.get("proposal_template", proposal.proposal_template) == "default"):
        # The read no longer seeds; it is made before the proposal is touched so an unreadable settings document is
        # part of the freeze (409 with stored lines, otherwise skipped). Only a proposal the hook can freeze reads it.
        try:
            get_profile(session)
        except Exception as exc:
            session.rollback()
            freeze_error = exc
    if contract_ids is not None:
        # The list wins over a legacy msa_template sent with it: msa_template is its mirror.
        data.pop("msa_template", None)
        proposal_contracts.set_contracts(session, proposal, contract_ids)
    elif data.get("msa_template") is not None and proposal_contracts.has_list(session, proposal):
        _validate_msa_template(session, data["msa_template"], organization_of(session))
        proposal_contracts.map_legacy_msa_template(session, proposal, data.pop("msa_template"))
    elif "msa_template" in data:
        _validate_msa_template(session, data["msa_template"], organization_of(session))
    for key, value in data.items():
        setattr(proposal, key, value)
    proposal.updated_at = datetime.now(timezone.utc)
    session.add(proposal)
    try:
        settled = _settle_acceptance(session, proposal, payload, status_before, principal)
    except offers.OfferRefused as refused:
        return JSONResponse(status_code=409, content={"detail": str(refused), "code": refused.code})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    frozen = None
    if settled or proposal.status != status_before and proposal.status in ("sent", "accepted"):
        # The quote is frozen in the same transaction as the status. With stored lines a failed freeze keeps the old
        # status (409); with none the freeze is best-effort and never blocks the owner's status change.
        has_lines = quote.has_quote(proposal)
        if freeze_error is not None:
            _freeze_failed(session, proposal, has_lines, freeze_error)
        else:
            frozen = _freeze_for_status(session, proposal, has_lines)
    if proposal.status == "sent" and status_before != "sent":
        # The day the client's wait counts from, saved with the status. Marked Sent again later, it is another row and
        # the wait starts over; a note or the move to Pending adds none.
        session.add(ProposalSend(proposal_id=proposal.id, sent_at=proposal.updated_at,
                                 quote_version=frozen.number if frozen is not None else None))
    session.commit()
    session.refresh(proposal)
    if offering_key is not None:
        proposal = bind_offering(session, proposal, offering_key, explicit=_explicit(payload, null_is_sent=True))
    return read_with_offering(session, proposal)


def _freeze_failed(session, proposal, has_lines: bool, exc: Exception) -> None:
    """A failed freeze: with stored lines the status change is refused (409); with none it is logged and skipped."""
    if has_lines:
        LOGGER.warning("quote freeze failed for proposal %s on status %s; status not changed: %s",
                       proposal.id, proposal.status, exc)
        session.rollback()
        raise HTTPException(
            status_code=409, detail=f"the quote could not be frozen, so the status was not changed: {exc}") from exc
    LOGGER.warning("quote freeze skipped for proposal %s on status %s: %s", proposal.id, proposal.status, exc)


def _freeze_for_status(session, proposal, has_lines: bool):
    """The quote version frozen for the new status; None when there is nothing to freeze or the freeze was skipped."""
    savepoint = session.begin_nested()
    try:
        version = quote_view.freeze_for_status(session, proposal, proposal.status)
        savepoint.commit()
        return version
    except Exception as exc:
        if savepoint.is_active:
            savepoint.rollback()
        _freeze_failed(session, proposal, has_lines, exc)
        return None


@router.delete("/{proposal_id}", dependencies=[PersonIfOffered])
def delete_proposal(proposal_id: UUID, session: SessionDep) -> dict:
    """Refuse while a review worker holds the evidence, then one delete that the database cascades to every child row
    (WS15), one commit, and only then the files. The file paths are collected as plain values before the delete: the
    document rows loaded here are deleted by the cascade, not by the ORM, and must not be touched after the commit."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")

    from app.services.adversarial.service import guard_proposal_delete
    from app.services.visuals import storage as visual_storage

    try:
        guard_proposal_delete(session, proposal_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    documents = session.exec(select(GeneratedDocument).where(GeneratedDocument.proposal_id == proposal_id)).all()
    paths = list(dict.fromkeys(path for document in documents for path in files_to_remove(session, document)))
    session.delete(proposal)
    session.commit()
    remove(paths)
    visual_storage.delete_proposal_files(proposal_id, owner=proposal)
    return {"status": "deleted", "proposal_id": str(proposal_id)}


@router.post("/{proposal_id}/qa", response_model=QARecordRead)
def create_qa_record(proposal_id: UUID, payload: QARecordCreate, session: SessionDep) -> QARecord:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    record = QARecord(proposal_id=proposal_id, **payload.model_dump())
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


@router.get("/{proposal_id}/qa", response_model=list[QARecordRead])
def list_qa_records(proposal_id: UUID, session: SessionDep) -> list[QARecord]:
    return list(session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id)).all())


def _explicit(payload, *, null_is_sent: bool = False) -> set[str]:
    """The planning fields the caller sent in this request; they win over the offering. On a create an explicit null is
    not sent, as for the creation defaults (app.services.creation_defaults.sent_fields); on an update it clears the
    field, so it counts (`null_is_sent`)."""
    return {name for name in PLANNING_FIELDS if name in payload.model_fields_set
            and (null_is_sent or getattr(payload, name, None) is not None)}


def _resolve_offering_or_422(session: Session, key: str):
    try:
        return resolve_offering(session, key)
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _creation_contracts(session: Session, proposal: Proposal, sent: set[str], contract_ids, offering):
    """A new proposal's starting contracts (proposal_contracts.creation_contracts), with msa_template set to their
    mirror; without a list the single msa_template is validated as before."""
    contracts = proposal_contracts.creation_contracts(
        session, organization_for(session, proposal.organization_id), sent_contract_ids=contract_ids,
        sent_msa_template=proposal.msa_template if "msa_template" in sent else None, offering=offering,
        private=bool(session.info.get("private_only")))
    if contracts is None:
        _validate_msa_template(session, proposal.msa_template, organization_of(session))
    proposal_contracts.apply_mirror(proposal, contracts)
    return contracts


def _validate_msa_template(session: Session, filename: str | None, organization_id: UUID | None = None) -> None:
    """A proposal may name a library contract by its frozen file name (no bucket call) or a template file as before."""
    if (filename or "").strip().lower() in {"", "none"}:
        return
    try:
        path = resolve_msa_path(filename, organization_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not contract_library.contract_exists(session, organization_id, filename):
        # Usually an organization default that names a file this deployment never had (the seeded MSA-2026.md
        # outside the legacy MSA organization); say what to do about it (UAT 2026-12-07).
        raise HTTPException(status_code=400, detail=(
            f"MSA template not found: {path.name}. Upload it under Contracts, or choose another default MSA "
            "(or No MSA) in Settings > Proposals > Contract."))


def _delete_generated_file(session: Session, document: GeneratedDocument) -> None:
    """Remove one document row's files now (document_storage.files_to_remove says which)."""
    remove(files_to_remove(session, document))
