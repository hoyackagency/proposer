import json
import logging
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from sqlmodel import Session, select

from app.api.deps import SessionDep
from app.core.tenancy import organization_of
from app.models import AgentRun, GeneratedDocument, Proposal, QARecord
from app.schemas.defaults_snapshot import SettingsDrift
from app.schemas.proposal import ProposalCreate, ProposalImportRequest, ProposalRead, ProposalUpdate
from app.schemas.qa import QARecordCreate, QARecordRead
from app.services.commercial import apply_support_default
from app.services.creation_defaults import CREATION_DEFAULT_FIELDS, apply_creation_defaults, sent_fields
from app.services.company_profile import get_profile
from app.services.document_storage import files_to_remove, remove
from app.services.msa_template_service import resolve_msa_path
from app.services.offering_binding import (PLANNING_FIELDS, bind_offering, read_many_with_offering, read_with_offering,
                                           resolve_offering)
from app.services import defaults_snapshot, file_store, proposal_sources, quote, quote_view
from app.services.import_service import strip_nul_bytes
from app.services.planning_documents import templates
from app.services.proposal_service import proposal_detail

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
    sent = sent_fields(payload)
    if session.info.get("private_only"):
        if payload.proposal_template not in (None, "default"):
            raise HTTPException(422, "Private drafts use the marketplace proposal template")
        payload = payload.model_copy(update={"msa_template": "none", "upwork_safe": True, "gov_attach_msa": False,
                                             "prepared_by": "Applicant", "include_visuals": False,
                                             "proposal_template": "default"})
        sent |= {"msa_template", "upwork_safe", "include_visuals", "proposal_template"}
    if payload.offering_key is not None:
        _resolve_offering_or_422(session, payload.offering_key)  # before anything is written
    scope = strip_nul_bytes(payload.scope or "").strip()  # blank means no scope
    unset = {name for name in CREATION_DEFAULT_FIELDS if getattr(payload, name, None) is None}
    proposal = Proposal.model_validate(
        payload.model_dump(exclude={"bid_context", "planning_document_kinds", "offering_key", "scope"} | unset)
    )
    proposal.bid_context_json = payload.bid_context.model_dump_json()
    proposal.planning_document_kinds_json = json.dumps(payload.planning_document_kinds)
    apply_creation_defaults(session, proposal, sent=sent)
    _validate_msa_template(proposal.msa_template, organization_of(session))
    apply_support_default(session, proposal, sent="support_annual_percent" in payload.model_fields_set)
    defaults_snapshot.stamp_new_proposal(session, proposal)
    session.add(proposal)
    if scope:
        # One transaction: the proposal and its selected "Scope of work" note (which makes it source-backed).
        session.flush()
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


@router.post("/import", response_model=ProposalRead)
def import_proposal(payload: ProposalImportRequest, session: SessionDep) -> Proposal:
    """Commit a reviewed ScanReport as a new proposal.

    Narrative sections and QA records are imported. Everything the scanner put
    in ``reference_only`` -- observed pricing, detected MSA text -- is stored on
    the draft run for audit and never reaches a client-facing section; a new
    proposal recomputes its own pricing.
    """
    report = payload.report
    proposal = Proposal(
        client_id=payload.client_id,
        title=payload.title or report.get("title") or "Imported Proposal",
        input_mode="imported",
        bid_context_json=payload.bid_context.model_dump_json(),
        gov_attach_msa=payload.gov_attach_msa,
        notes=payload.notes,
    )
    sent = sent_fields(payload, ("proposal_template", "msa_template"))
    for name in sent:
        setattr(proposal, name, getattr(payload, name))
    apply_creation_defaults(session, proposal, sent=sent)
    _validate_msa_template(proposal.msa_template, organization_of(session))
    apply_support_default(session, proposal, sent=False)
    defaults_snapshot.stamp_new_proposal(session, proposal)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)

    for record in report.get("qa_records", []):
        session.add(
            QARecord(
                proposal_id=proposal.id,
                section=record.get("section", "imported"),
                question_key=record.get("question_key", "imported"),
                question=record.get("question", "Imported section"),
                answer=record.get("answer", ""),
            )
        )

    sections = report.get("sections", {})
    draft = {
        "overview_objectives": sections.get("overview_objectives", ""),
        "issues_you_face": sections.get("issues_you_face", ""),
        "solutions_that_define_success": sections.get("solutions_that_define_success", ""),
        "scope_limitations": report.get("scope_limitations", []),
        "pricing": "",
        "executive_summary": sections.get("executive_summary", ""),
        "adversarial_estimate_notes": [],
        "research_plan": [],
        "pricing_model": None,
    }
    session.add(
        AgentRun(
            proposal_id=proposal.id,
            agent_name="proposal_writer",
            input_json=json.dumps(
                {
                    "source": "import",
                    "filename": payload.filename,
                    "reference_only": report.get("reference_only", {}),
                    "flagged_figures": report.get("flagged_figures", []),
                    "unmapped": report.get("unmapped", []),
                }
            ),
            output_json=json.dumps(draft),
            model_used="imported",
            status="completed",
        )
    )
    session.commit()
    session.refresh(proposal)
    return proposal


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


@router.get("/{proposal_id}")
def get_proposal(proposal_id: UUID, session: SessionDep) -> dict:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    detail = proposal_detail(session, proposal)
    extra = read_with_offering(session, proposal)
    return {**detail, "offering_key": extra.offering_key, "effective_review_gate": extra.effective_review_gate}


@router.get("/{proposal_id}/settings-drift", response_model=SettingsDrift)
def settings_drift(proposal_id: UUID, session: SessionDep) -> SettingsDrift:
    """Which organization defaults changed since the proposal's current draft was written (the redraft warning)."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return defaults_snapshot.drift(session, proposal)


@router.get("/{proposal_id}/msa-fields")
def get_msa_fields(proposal_id: UUID, session: SessionDep) -> dict:
    """How the attached MSA will be filled: values for every placeholder and the ones still missing."""
    from app.models import Client
    from app.schemas.proposal_writer import ProposalDraft
    from app.services import document_service, engagement_binding
    from app.services.engine_pricing import bind_standard
    from app.services.identity import identity_for, identity_scope
    from app.services.msa_fields import binds_schedules, drop_unknown_address, fill_msa, msa_values_and_gaps, used_keys
    from app.services.msa_template_service import read_msa_template
    from app.services.quote import has_quote

    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if document_service._msa_hidden(proposal):
        return {"template": None, "binds_schedules": False, "values": {}, "missing": [], "placeholders": []}
    text = read_msa_template(proposal.msa_template, proposal.organization_id)
    draft = document_service.latest_proposal_draft(session, proposal_id) if proposal.proposal_template != "gov" else None
    draft = bind_standard(session, proposal, draft)
    if isinstance(draft, ProposalDraft) and has_quote(proposal):
        # The quote block's deposit reads the bound schedule, as the export does; without lines nothing changes.
        draft = engagement_binding.bind(session, proposal, draft, charts=False)
    with identity_scope(identity_for(session, proposal=proposal)):
        values, gaps = msa_values_and_gaps(proposal, session.get(Client, proposal.client_id),
                                          draft if isinstance(draft, ProposalDraft) else None)
    used = used_keys(text)
    _, missing = fill_msa(drop_unknown_address(text, gaps), values)
    return {
        "template": proposal.msa_template,
        "binds_schedules": binds_schedules(text),
        "values": {key: value for key, value in values.items() if key in used},
        "missing": missing,
        "placeholders": [key for key in gaps if key in used],
    }


@router.patch("/{proposal_id}", response_model=ProposalRead)
def update_proposal(proposal_id: UUID, payload: ProposalUpdate, session: SessionDep) -> ProposalRead:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    data = payload.model_dump(exclude_unset=True)
    if proposal.membership_id is not None:
        invariant = {"msa_template": "none", "upwork_safe": True, "gov_attach_msa": False,
                     "include_visuals": False, "proposal_template": "default"}
        if any(key in data and data[key] != value for key, value in invariant.items()):
            raise HTTPException(422, "Private drafts use the marketplace proposal template")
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
    if "msa_template" in data:
        _validate_msa_template(data["msa_template"], organization_of(session))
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
    for key, value in data.items():
        setattr(proposal, key, value)
    proposal.updated_at = datetime.now(timezone.utc)
    session.add(proposal)
    if proposal.status != status_before and proposal.status in ("sent", "accepted"):
        # The quote is frozen in the same transaction as the status. With stored lines a failed freeze keeps the old
        # status (409); with none the freeze is best-effort and never blocks the owner's status change.
        has_lines = quote.has_quote(proposal)
        if freeze_error is not None:
            _freeze_failed(session, proposal, has_lines, freeze_error)
        else:
            _freeze_for_status(session, proposal, has_lines)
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


def _freeze_for_status(session, proposal, has_lines: bool) -> None:
    savepoint = session.begin_nested()
    try:
        quote_view.freeze_for_status(session, proposal, proposal.status)
        savepoint.commit()
    except Exception as exc:
        if savepoint.is_active:
            savepoint.rollback()
        _freeze_failed(session, proposal, has_lines, exc)


@router.delete("/{proposal_id}")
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


def _resolve_offering_or_422(session: Session, key: str) -> None:
    try:
        resolve_offering(session, key)
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _validate_msa_template(filename: str | None, organization_id: UUID | None = None) -> None:
    if (filename or "").strip().lower() in {"", "none"}:
        return
    try:
        path = resolve_msa_path(filename, organization_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not path.is_file() and not file_store.stored(path):
        # Usually an organization default that names a file this deployment never had (the seeded MSA-2026.md
        # outside the legacy MSA organization); say what to do about it (UAT 2026-12-07).
        raise HTTPException(status_code=400, detail=(
            f"MSA template not found: {path.name}. Upload it under Contracts, or choose another default MSA "
            "(or No MSA) in Settings > Proposals > Contract."))


def _delete_generated_file(session: Session, document: GeneratedDocument) -> None:
    """Remove one document row's files now (document_storage.files_to_remove says which)."""
    remove(files_to_remove(session, document))
