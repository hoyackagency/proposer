"""The contract library (phase 13, OD-3, FB-22): an organization's named contracts, stored in the proposer database.

A contract has a human title of any wording and one of five kinds. Its file name is derived once from the title, with
``msa_template_service.sanitize_msa_filename``, and frozen: proposals name their contract by file name
(``Proposal.msa_template``), so a rename changes only the title. Nothing here calls the storage bucket on a save.

Every query filters by the organization explicitly, as well as through the session's tenancy scope, because some
callers (renderers, workers) hold a session that sees every organization.
"""
import logging
from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from sqlalchemy import func
from sqlalchemy import select as core_select
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.tenancy import organization_of
from app.models import Client, ContractTemplate, Proposal
from app.schemas.contract import (
    BODY_MAX_CHARS,
    KIND_LABELS,
    TITLE_MAX_CHARS,
    ContractCreate,
    ContractDetail,
    ContractPreview,
    ContractRead,
    ContractUpdate,
    clean_title,
)
from app.services import file_store, msa_template_service
from app.services.settings_store import get_org_settings

__all__ = ["BODY_MAX_CHARS", "adopt_files", "contract_exists", "create_contract", "delete_contract", "get_contract",
           "list_contracts", "preview", "references", "text_for_filename", "to_detail", "to_read", "update_contract"]

LOGGER = logging.getLogger(__name__)

# Headings a proposal document already uses: a contract titled like one would print a second section of that name.
# "Master Services Agreement" stays allowed: it is the heading an MSA has always printed under.
_EXTRA_RESERVED = ("Table of Contents", "Contract Attachment")
_ALLOWED_HEADING = "master services agreement"
_FALLBACK_FILENAME = "Contract.md"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def refused(field: str, message: str, value: object = None) -> RequestValidationError:
    """FastAPI's 422 for one body field, so the client shows the message beside that field."""
    return RequestValidationError([{"type": "value_error", "loc": ("body", field), "msg": message,
                                    "input": None if field == "body_markdown" else value}])


def _of_organization(organization_id: UUID | None):
    column = ContractTemplate.organization_id
    return column.is_(None) if organization_id is None else column == organization_id


def _reserved_titles() -> set[str]:
    from app.services import document_service  # lazily: document_service imports half the app

    headings = {item.lower() for item in document_service.TOC_ITEMS}
    headings |= {item.lower() for item in _EXTRA_RESERVED}
    headings.discard(_ALLOWED_HEADING)
    return headings


def check_title(session: Session, organization_id: UUID | None, title: str, *, exclude: UUID | None = None) -> str:
    """The title as stored, or a 422 on `title`: a proposal heading, or a name another live contract already has."""
    title = clean_title(title)
    if title.lower() in _reserved_titles():
        raise refused("title", f'"{title}" is the name of a proposal section. Choose another name.', title)
    taken = select(ContractTemplate.id).where(
        _of_organization(organization_id), ContractTemplate.archived_at.is_(None),
        func.lower(ContractTemplate.title) == title.lower())
    if exclude is not None:
        taken = taken.where(ContractTemplate.id != exclude)
    if session.exec(taken).first() is not None:
        raise refused("title", f'The name "{title}" is taken by another contract. Choose another name.', title)
    return title


def frozen_filename(session: Session, organization_id: UUID | None, title: str) -> str:
    """The file name a new contract keeps for good: from its title, with " 2", " 3", ... until no contract of the
    organization (archived ones included) has it."""
    try:
        base = msa_template_service.sanitize_msa_filename(title.replace("/", " ").replace("\\", " "))
    except ValueError:
        base = _FALLBACK_FILENAME
    stem = base[:-3] if base.lower().endswith(".md") else base
    stem = stem[:190].strip() or "Contract"
    used = {name.lower() for name in session.exec(
        select(ContractTemplate.filename).where(_of_organization(organization_id))).all()}
    candidate, number = f"{stem}.md", 1
    while candidate.lower() in used:
        number += 1
        candidate = f"{stem} {number}.md"
    return candidate


def to_read(row: ContractTemplate) -> ContractRead:
    return ContractRead(
        id=row.id, title=row.title, kind=row.kind, kind_label=KIND_LABELS.get(row.kind, row.kind),
        filename=row.filename, version=row.version, include_by_default=row.include_by_default, position=row.position,
        archived=row.archived_at is not None, source_filename=row.source_filename, characters=len(row.body_markdown),
        created_at=row.created_at, updated_at=row.updated_at)


def to_detail(row: ContractTemplate) -> ContractDetail:
    return ContractDetail(**to_read(row).model_dump(), body_markdown=row.body_markdown)


def create_contract(session: Session, payload: ContractCreate) -> ContractTemplate:
    organization_id = organization_of(session)
    title = check_title(session, organization_id, payload.title)
    row = ContractTemplate(
        organization_id=organization_id, title=title, kind=payload.kind,
        filename=frozen_filename(session, organization_id, title), body_markdown=payload.body_markdown,
        source_filename=payload.source_filename, include_by_default=payload.include_by_default,
        position=payload.position)
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def list_contracts(session: Session) -> list[ContractTemplate]:
    """The organization's library: live contracts, by position and then title. A workspace with no contracts at all
    first adopts its existing Markdown contract files (``adopt_files``)."""
    organization_id = organization_of(session)
    adopt_files(session, organization_id)
    return list(session.exec(
        select(ContractTemplate)
        .where(_of_organization(organization_id), ContractTemplate.archived_at.is_(None))
        .order_by(ContractTemplate.position, func.lower(ContractTemplate.title))).all())


def get_contract(session: Session, contract_id: UUID) -> ContractTemplate:
    """One of the organization's contracts, archived ones included, or 404."""
    row = session.get(ContractTemplate, contract_id)
    if row is None or row.organization_id != organization_of(session):
        raise HTTPException(status_code=404, detail="Contract not found")
    return row


def update_contract(session: Session, row: ContractTemplate, payload: ContractUpdate) -> ContractTemplate:
    """Rename (the title only: the file name stays), edit the text (a changed text is a new version), change the kind,
    the include-on-new-proposals flag or the place in the library."""
    if payload.title is not None:
        row.title = check_title(session, row.organization_id, payload.title, exclude=row.id)
    if payload.kind is not None:
        row.kind = payload.kind
    if payload.body_markdown is not None and payload.body_markdown != row.body_markdown:
        row.body_markdown = payload.body_markdown
        row.version += 1
    if payload.include_by_default is not None:
        row.include_by_default = payload.include_by_default and row.archived_at is None
    if payload.position is not None:
        row.position = payload.position
    row.updated_at = _now()
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def references(session: Session, contract: ContractTemplate) -> int:
    """How many things still name the contract: the organization's proposals naming its file or listing it (every
    one, private ones included: the counts run below the session's tenancy scope), its offerings listing it as a
    default contract, and the workspace default."""
    from app.models import Campaign, ProposalContract

    proposals = Proposal.__table__
    organization = (proposals.c.organization_id.is_(None) if contract.organization_id is None
                    else proposals.c.organization_id == contract.organization_id)
    connection = session.connection()
    count = connection.execute(
        core_select(func.count()).select_from(proposals)
        .where(organization, proposals.c.msa_template == contract.filename)).scalar_one()
    listed = ProposalContract.__table__
    count += connection.execute(
        core_select(func.count()).select_from(listed).where(listed.c.contract_id == contract.id)).scalar_one()
    campaigns = Campaign.__table__
    own_campaigns = (campaigns.c.organization_id.is_(None) if contract.organization_id is None
                     else campaigns.c.organization_id == contract.organization_id)
    lists = connection.execute(core_select(campaigns.c.default_contract_ids_json).where(
        own_campaigns, campaigns.c.default_contract_ids_json.is_not(None))).scalars().all()
    count += sum(1 for value in lists if str(contract.id) in _ids_of(value))
    default = get_org_settings(session, contract.organization_id).contract.default_msa_template
    return int(count) + (1 if default == contract.filename else 0)


def _ids_of(value: str | None) -> set[str]:
    """The contract ids of an offering's stored default list (``campaign.default_contract_ids_json``)."""
    import json

    try:
        items = json.loads(value or "[]")
    except ValueError:
        return set()
    return {str(item) for item in items} if isinstance(items, list) else set()


def delete_contract(session: Session, row: ContractTemplate) -> tuple[str, int]:
    """Delete a contract nothing names; archive one a proposal or the workspace default still names, so they keep it
    (it leaves the library list and is no longer included on new proposals). Returns the outcome and the count."""
    count = references(session, row)
    if count:
        row.archived_at = row.archived_at or _now()
        row.include_by_default = False
        row.updated_at = _now()
        session.add(row)
        session.commit()
        return "archived", count
    session.delete(row)
    session.commit()
    return "deleted", 0


def _sample_client() -> Client:
    return Client(company_name="Sample Client, Inc.", address="123 Example Street, Suite 100, San Antonio TX 78205")


def preview(session: Session, row: ContractTemplate, client_id: UUID | None = None) -> ContractPreview:
    """The contract with its placeholders filled from the workspace's contract details and a client (a sample one
    unless `client_id` names one of the workspace's clients), as the MSA template preview fills them."""
    from app.services.defaults_snapshot import current_defaults
    from app.services.document_service import _fill_msa_template, _populate_msa_customer_fields

    client = session.get(Client, client_id) if client_id else _sample_client()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    defaults = current_defaults(session, organization_of(session)).msa_fields
    content = _populate_msa_customer_fields(
        _fill_msa_template(row.body_markdown, None, client, None, defaults=defaults), client)
    return ContractPreview(id=row.id, title=row.title, filename=row.filename, client=client.company_name,
                           is_sample=client_id is None, content=content)


def _first_heading(body: str) -> str:
    for line in body.splitlines():
        if line.startswith("# "):
            return clean_title(line[2:])[:TITLE_MAX_CHARS].strip()
    return ""


def _adopted_title(heading: str, label: str, used: set[str]) -> str:
    """The file's first heading, else its label; one already taken or naming a proposal section gets the label added,
    then a number."""
    reserved = _reserved_titles()
    candidates = [heading, f"{heading} ({label})" if heading else "", label]
    for candidate in (clean_title(item)[:TITLE_MAX_CHARS].strip() for item in candidates):
        if candidate and candidate.lower() not in used and candidate.lower() not in reserved:
            return candidate
    base, number = (clean_title(label) or "Contract")[:TITLE_MAX_CHARS - 4].strip(), 2
    while f"{base} {number}".lower() in used:
        number += 1
    return f"{base} {number}"


def adopt_files(session: Session, organization_id: UUID | None) -> int:
    """Bring a workspace's existing Markdown contract files into the library, once: only while it has no contract rows
    at all. Each file becomes an MSA row under its own file name (the one proposals name), titled by its first heading,
    included on new proposals when it is the workspace default. The files stay where they are. A storage refusal is
    logged and the list goes on without them; the next list tries again. Returns how many rows were added."""
    if session.exec(select(ContractTemplate.id).where(_of_organization(organization_id))).first() is not None:
        return 0
    default = get_org_settings(session, organization_id).contract.default_msa_template
    try:
        files = msa_template_service.list_msa_templates(organization_id, default=default)
        bodies = [msa_template_service.read_msa_template(item.filename, organization_id) for item in files]
    except file_store.StorageError as error:
        LOGGER.warning("contracts.adopt_failed organization=%s error=%s", organization_id, type(error).__name__)
        return 0
    if not files:
        return 0
    used: set[str] = set()
    for position, (item, body) in enumerate(zip(files, bodies, strict=True)):
        title = _adopted_title(_first_heading(body), msa_template_service._label_from_filename(item.filename), used)
        used.add(title.lower())
        session.add(ContractTemplate(
            organization_id=organization_id, title=title, kind="msa", filename=item.filename, body_markdown=body,
            source_filename=item.filename, include_by_default=item.is_default, position=position))
    try:
        session.commit()
    except IntegrityError:  # another request adopted the same files first
        session.rollback()
        return 0
    LOGGER.info("contracts.adopted organization=%s count=%d", organization_id, len(files))
    return len(files)


def text_for_filename(session: Session, organization_id: UUID | None, filename: str | None) -> str | None:
    """The text of the organization's contract with this frozen file name (archived ones included), or None. No bucket
    call. The organization is filtered explicitly: renderers and workers may hold an unscoped session."""
    if not filename:
        return None
    return session.exec(select(ContractTemplate.body_markdown).where(
        _of_organization(organization_id), ContractTemplate.filename == filename)).first()


def contract_exists(session: Session, organization_id: UUID | None, filename: str | None) -> bool:
    """Whether a proposal may name this file: a library contract of the organization (no bucket call), else a template
    file as proposal validation checks it today (on disk, or in the bucket). "none" (no MSA) names no contract."""
    if (filename or "").strip().lower() in {"", msa_template_service.NO_MSA}:
        return False
    if text_for_filename(session, organization_id, filename) is not None:
        return True
    try:
        path = msa_template_service.resolve_msa_path(filename, organization_id)
    except ValueError:
        return False
    return path.is_file() or file_store.stored(path)
