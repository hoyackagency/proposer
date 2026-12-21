"""Persist member-private setup proposals. Callers control the transaction boundary."""
from datetime import UTC, datetime
from pathlib import PureWindowsPath

from app.core.tenancy import organization_of
from app.models import Campaign, ContractTemplate, SetupFill
from app.schemas.setup_fill import SetupFillRead
from app.services.settings_store import get_org_settings
from app.services.setup_fill import diff, parse, sources
from app.services.upload_guard import MAX_UPLOAD_BYTES
from fastapi import HTTPException
from sqlmodel import select


def create(session, principal, membership_id, *, path, source_kind, source_name, sha256, chars, scope, status,
           source_text=None) -> SetupFill:
    row = SetupFill(organization_id=principal.organization_id, membership_id=membership_id, status=status, path=path,
                    source_kind=source_kind, source_name=source_name, source_sha256=sha256, source_chars=chars,
                    source_text=source_text, scope=scope)
    session.add(row)
    session.flush()
    return row


def _finish(session, row, status):
    row.status = status
    row.finished_at = row.updated_at = datetime.now(UTC)
    row.source_text = None
    session.flush()
    return row


def complete(session, row, sections, warnings):
    row.result_json = {"sections": [section.model_dump(mode="json") for section in sections]}
    row.warnings = warnings
    row.error = None
    return _finish(session, row, "completed")


def fail(session, row, message):
    row.error = message[:500]
    return _finish(session, row, "failed")


def get(session, fill_id) -> SetupFill:
    org = organization_of(session)
    member = session.info.get("membership_id")
    if org and member:
        row = session.exec(select(SetupFill).where(SetupFill.id == fill_id, SetupFill.organization_id == org,
                                                   SetupFill.membership_id == member)).first()
        if row:
            return row
    raise HTTPException(404, "Setup fill not found.")


def read(row: SetupFill) -> SetupFillRead:
    public = row.model_dump(include=set(SetupFillRead.model_fields))
    return SetupFillRead.model_validate({**public, "sections": row.result_json.get("sections", [])})


def start(session, principal, membership_id, *, text=None, file=None, scope=None) -> SetupFill:
    if not membership_id or not principal:
        raise HTTPException(403, "Sign in to your workspace to start setup.")
    if (text is None) == (file is None):
        raise HTTPException(422, "Paste a reply or upload one file.")
    try:
        scope = diff.normalize_scope(scope)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    name = None
    if file is not None:
        path = PureWindowsPath(file.filename or "")
        name = "".join(c for c in path.name if c.isprintable())[:200]
        text, digest, chars = sources.text_of(path.name, file.file.read(MAX_UPLOAD_BYTES + 1))
    else:
        text, digest, chars = sources.text_of("paste.txt", text.encode("utf-8"))
    csv = (file is not None and path.suffix.lower() == ".csv") or parse.has_csv_header(text)
    reader = parse.parse_csv if csv else parse.parse_reply
    document, _ = reader(text.encode("utf-8"))
    settings = get_org_settings(session, principal.organization_id)
    # The library's list_contracts adopts files on first use. A review must make no library writes.
    org = principal.organization_id
    offerings = contracts = ()
    if "services" in document:
        offerings = session.exec(select(Campaign.id, Campaign.offering_key, Campaign.name, Campaign.updated_at).where(
            Campaign.organization_id == org, Campaign.kind == "offering")).all()
    if "contracts" in document:
        contracts = session.exec(select(ContractTemplate.id, ContractTemplate.title, ContractTemplate.version,
                                        ContractTemplate.updated_at).where(
            ContractTemplate.organization_id == org, ContractTemplate.archived_at.is_(None))).all()
    warnings = []
    sections = diff.propose(document, scope, settings, offerings, contracts, warnings=warnings, csv=csv)
    if not sections:
        raise HTTPException(422, "This reply has no setup sections in the selected scope.")
    row = create(session, principal, membership_id, path="csv" if csv else "structured",
                 source_kind="file" if name else "paste",
                 source_name=name, sha256=digest, chars=chars, scope=scope, status="running")
    return complete(session, row, sections, warnings)
