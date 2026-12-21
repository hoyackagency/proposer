"""The contract library (phase 13, OD-3, FB-22): an organization's named contracts, stored in the proposer database.

A contract has a human title of any wording and one of five kinds. Its file name is derived once from the title, with
``msa_template_service.sanitize_msa_filename``, and frozen: proposals name their contract by file name
(``Proposal.msa_template``), so a rename changes only the title. Nothing here calls the storage bucket on a save.

Every query filters by the organization explicitly, as well as through the session's tenancy scope, because some
callers (renderers, workers) hold a session that sees every organization.
"""
from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from sqlalchemy import func
from sqlmodel import Session, select

from app.core.tenancy import organization_of
from app.models import ContractTemplate
from app.schemas.contract import BODY_MAX_CHARS, KIND_LABELS, ContractCreate, ContractDetail, ContractRead, clean_title
from app.services import msa_template_service

__all__ = ["BODY_MAX_CHARS", "create_contract", "get_contract", "list_contracts", "to_detail", "to_read"]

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
    """The organization's library: live contracts, by position and then title."""
    organization_id = organization_of(session)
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
