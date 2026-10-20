import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from sqlmodel import Session, select

from app.api.deps import SessionDep
from app.core.config import get_settings
from app.models import (
    EngineRun,
    AgentRun,
    CrossExamination,
    GeneratedDocument,
    PainChainAnalysis,
    PricingModel,
    Proposal,
    QARecord,
    Transcript,
)
from app.schemas.proposal import ProposalCreate, ProposalImportRequest, ProposalRead, ProposalUpdate
from app.schemas.qa import QARecordCreate, QARecordRead
from app.services.msa_template_service import resolve_msa_path
from app.services.proposal_service import proposal_detail

router = APIRouter(prefix="/proposals", tags=["proposals"])


@router.post("", response_model=ProposalRead)
def create_proposal(payload: ProposalCreate, session: SessionDep) -> Proposal:
    _validate_msa_template(payload.msa_template)
    proposal = Proposal.model_validate(payload.model_dump(exclude={"bid_context"}))
    proposal.bid_context_json = payload.bid_context.model_dump_json()
    if "support_annual_percent" not in payload.model_fields_set:
        from app.services.company_profile import get_profile

        proposal.support_annual_percent = get_profile(session).default_support_annual_percent
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal


@router.post("/import", response_model=ProposalRead)
def import_proposal(payload: ProposalImportRequest, session: SessionDep) -> Proposal:
    """Commit a reviewed ScanReport as a new proposal.

    Narrative sections and QA records are imported. Everything the scanner put
    in ``reference_only`` -- observed pricing, detected MSA text -- is stored on
    the draft run for audit and never reaches a client-facing section; a new
    proposal recomputes its own pricing.
    """
    _validate_msa_template(payload.msa_template)
    report = payload.report
    proposal = Proposal(
        client_id=payload.client_id,
        title=payload.title or report.get("title") or "Imported Proposal",
        msa_template=payload.msa_template,
        input_mode="imported",
        proposal_template=payload.proposal_template,
        bid_context_json=payload.bid_context.model_dump_json(),
        gov_attach_msa=payload.gov_attach_msa,
        notes=payload.notes,
    )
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
def list_proposals(session: SessionDep, client_id: UUID | None = Query(None)) -> list[Proposal]:
    statement = select(Proposal).order_by(Proposal.created_at.desc())
    if client_id is not None:
        statement = statement.where(Proposal.client_id == client_id)
    return list(session.exec(statement).all())


@router.get("/{proposal_id}")
def get_proposal(proposal_id: UUID, session: SessionDep) -> dict:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return proposal_detail(session, proposal)


@router.get("/{proposal_id}/msa-fields")
def get_msa_fields(proposal_id: UUID, session: SessionDep) -> dict:
    """How the attached MSA will be filled: values for every placeholder and the ones still missing."""
    from app.models import Client
    from app.schemas.proposal_writer import ProposalDraft
    from app.services import document_service
    from app.services.engine_pricing import bind_standard
    from app.services.msa_fields import binds_schedules, fill_msa, msa_values_and_gaps, used_keys
    from app.services.msa_template_service import read_msa_template

    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if document_service._msa_hidden(proposal):
        return {"template": None, "binds_schedules": False, "values": {}, "missing": [], "placeholders": []}
    text = read_msa_template(proposal.msa_template)
    draft = document_service.latest_proposal_draft(session, proposal_id) if proposal.proposal_template != "gov" else None
    draft = bind_standard(session, proposal, draft)
    values, gaps = msa_values_and_gaps(proposal, session.get(Client, proposal.client_id), draft if isinstance(draft, ProposalDraft) else None)
    used = used_keys(text)
    _, missing = fill_msa(text, values)
    return {
        "template": proposal.msa_template,
        "binds_schedules": binds_schedules(text),
        "values": {key: value for key, value in values.items() if key in used},
        "missing": missing,
        "placeholders": [key for key in gaps if key in used],
    }


@router.patch("/{proposal_id}", response_model=ProposalRead)
def update_proposal(proposal_id: UUID, payload: ProposalUpdate, session: SessionDep) -> Proposal:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    data = payload.model_dump(exclude_unset=True)
    for key in ("proposal_template", "bid_context", "gov_attach_msa", "include_charts", "include_glance", "include_visuals"):
        if key in data and data[key] is None:
            raise HTTPException(status_code=422, detail=f"{key} cannot be null")
    if "bid_context" in data:
        data["bid_context_json"] = json.dumps(data.pop("bid_context"))
    if "experience" in data:
        data["experience_json"] = json.dumps(data.pop("experience") or {})
    if "payment_terms" in data:
        terms = data.pop("payment_terms")
        data["payment_terms_json"] = json.dumps(terms) if terms else None
    if "msa_fields" in data:
        data["msa_fields_json"] = json.dumps(data.pop("msa_fields") or {})
    if "msa_template" in data:
        _validate_msa_template(data["msa_template"])
    for key, value in data.items():
        setattr(proposal, key, value)
    proposal.updated_at = datetime.now(timezone.utc)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal


@router.delete("/{proposal_id}")
def delete_proposal(proposal_id: UUID, session: SessionDep) -> dict:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")

    from app.services.adversarial.service import delete_reviews
    try:
        delete_reviews(session, proposal_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    documents = list(session.exec(select(GeneratedDocument).where(GeneratedDocument.proposal_id == proposal_id)).all())
    for model in (AgentRun, CrossExamination, EngineRun, PainChainAnalysis, PricingModel, QARecord, Transcript):
        for record in session.exec(select(model).where(model.proposal_id == proposal_id)).all():
            session.delete(record)
    for document in documents:
        _delete_generated_file(session, document)
        session.delete(document)
    from app.services.visuals import service as visual_service, storage as visual_storage
    visual_service.delete_rows(session, proposal_id)
    session.flush()  # children must be deleted before the proposal: no ORM relationship orders the DELETEs
    session.delete(proposal)
    session.commit()
    visual_storage.delete_proposal_files(proposal_id)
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


def _validate_msa_template(filename: str | None) -> None:
    if (filename or "").strip().lower() in {"", "none"}:
        return
    try:
        path = resolve_msa_path(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not path.exists():
        raise HTTPException(status_code=400, detail="MSA template not found")


def _delete_generated_file(session: Session, document: GeneratedDocument) -> None:
    """Remove a document's file, and the by-products its export left beside it, from the configured directory.

    Nothing outside settings.generated_documents_dir is ever unlinked, and nothing a document row of another proposal
    still names: two proposals with the same title and version export to the same paths, so a shared file stays until
    the last of them goes. A PDF's by-products go with it: the standard export's .print.html and the Markdown it was
    rendered from (<slug>-<version>.md), and the Gov export's <slug>-gov-<hex>.html.
    """
    try:
        root = Path(get_settings().generated_documents_dir).resolve()
        resolved = _resolve_storage_key(document.storage_key, root)
    except (OSError, RuntimeError):  # unreadable path, or a symlink loop (RuntimeError on Python 3.12)
        return
    if root not in resolved.parents or not resolved.is_file():
        return
    if _named_by_another_proposal(session, document, resolved, root):
        return

    resolved.unlink(missing_ok=True)
    if resolved.suffix != ".pdf":
        return
    for by_product in (resolved.with_suffix(".print.html"), resolved.with_suffix(".html"), resolved.with_suffix(".md")):
        if by_product.is_file() and not _named_by_another_proposal(session, document, by_product, root):
            by_product.unlink(missing_ok=True)


def _resolve_storage_key(storage_key: str, root: Path) -> Path:
    """The file a storage key names. export_check.gate.finish() stores str(directory / name): an absolute key stands
    alone, and a relative one is relative to the working directory the export ran in, with the directory already in it
    (generated_documents/<file> under the default setting). That reading wins whenever it lands inside the root, so a
    nested generated_documents/generated_documents/<file> can never shadow the real file; any other relative key (a
    bare file name) is a file in the configured directory, not one in the current directory."""
    path = Path(storage_key)
    if path.is_absolute():
        return path.resolve()
    from_cwd = (Path.cwd() / path).resolve()
    if root in from_cwd.parents:
        return from_cwd
    return (root / path).resolve()


def _named_by_another_proposal(session: Session, document: GeneratedDocument, path: Path, root: Path) -> bool:
    """Whether a document row of another proposal names the file.

    Rows of this proposal never protect each other: a re-export of one version writes the same path again and adds a
    row, and all of them go with the proposal. The query does not flush, so the route's pending deletes stay pending
    until its own flush.
    """
    with session.no_autoflush:
        candidates = session.exec(
            select(GeneratedDocument).where(
                GeneratedDocument.proposal_id != document.proposal_id,
                GeneratedDocument.storage_key.endswith(path.name, autoescape=True),  # type: ignore[attr-defined]
            )
        ).all()
    for other in candidates:
        try:
            if _resolve_storage_key(other.storage_key, root) == path:
                return True
        except (OSError, RuntimeError):
            continue
    return False
