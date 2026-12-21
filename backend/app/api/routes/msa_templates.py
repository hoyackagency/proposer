"""The older contract (MSA) template routes, kept for older clients and the MCP msa tools (phase 13, OD-3).

Request and response shapes are unchanged, but every route reads and writes the contract library
(``app.services.contract_library``): a template's file name is a library contract's frozen file name, its label is the
contract's title. Creating, renaming and deleting make no storage-bucket call (FB-22, diagnosis cause 4). A file name
with no library contract still reads today's file chain. Writes stay an owner's (``require_caller``, "msa-templates").
"""
from pathlib import Path
from uuid import UUID

from app.api.deps import SessionDep
from app.core.tenancy import organization_of
from app.models import Client, ContractTemplate
from app.schemas.contract import ContractCreate, ContractUpdate
from app.schemas.msa_template import (
    MSATemplateCreate,
    MSATemplateRead,
    MSATemplateRename,
)
from app.services import contract_library
from app.services.defaults_snapshot import current_defaults
from app.services.document_service import _populate_msa_customer_fields
from app.services.msa_template_service import read_msa_template, sanitize_msa_filename
from fastapi import APIRouter, HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import func
from sqlmodel import Session, select

router = APIRouter(prefix="/msa-templates", tags=["msa-templates"])

_SAMPLE_CLIENT = Client(
    company_name="Sample Client, Inc.",
    address="123 Example Street, Suite 100, San Antonio TX 78205",
)
NOT_FOUND = "MSA template not found"


def _of_organization(organization_id: UUID | None):
    column = ContractTemplate.organization_id
    return column.is_(None) if organization_id is None else column == organization_id


def _default_filename(session: Session) -> str | None:
    """The first MSA-kind contract included on new proposals, in library order: the template marked as the default."""
    return session.exec(
        select(ContractTemplate.filename)
        .where(_of_organization(organization_of(session)), ContractTemplate.archived_at.is_(None),
               ContractTemplate.kind == "msa", ContractTemplate.include_by_default.is_(True))
        .order_by(ContractTemplate.position, func.lower(ContractTemplate.title))).first()


def _read(row: ContractTemplate, default: str | None) -> MSATemplateRead:
    return MSATemplateRead(filename=row.filename, label=row.title, is_default=row.filename == default)


def _row(session: Session, filename: str, *, archived: bool = True) -> ContractTemplate | None:
    """The organization's contract with this file name (as sent, else as sanitized), or None."""
    names = [filename]
    try:
        names.append(sanitize_msa_filename(filename))
    except ValueError:
        pass
    for name in dict.fromkeys(names):
        query = select(ContractTemplate).where(_of_organization(organization_of(session)),
                                               ContractTemplate.filename == name)
        if not archived:
            query = query.where(ContractTemplate.archived_at.is_(None))
        row = session.exec(query).first()
        if row is not None:
            return row
    return None


def _found(session: Session, filename: str, *, archived: bool = True) -> ContractTemplate:
    """The contract with this file name, after the workspace's existing template files were adopted, or 404."""
    contract_library.adopt_files(session, organization_of(session))
    row = _row(session, filename, archived=archived)
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return row


def _refusal(error: ValidationError | RequestValidationError, fields: dict[str, str]) -> RequestValidationError:
    """A library refusal located at this route's own body fields (title -> filename, body_markdown -> content)."""
    items = []
    for item in error.errors():
        loc = tuple(str(part) for part in item.get("loc", ()))
        field = loc[-1] if loc else ""
        items.append({"type": item.get("type", "value_error"), "loc": ("body", fields.get(field, field)),
                      "msg": item.get("msg", "Invalid value."), "input": None})
    return RequestValidationError(items)


def _title_from(name: str) -> str:
    name = name.strip()
    return name[:-3].strip() if name.lower().endswith(".md") else name


def _text(session: Session, filename: str) -> str:
    row = _row(session, filename)
    if row is not None:
        return row.body_markdown.strip()
    try:
        return read_msa_template(filename, organization_of(session))  # a file with no library contract
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("", response_model=list[MSATemplateRead])
def list_templates(session: SessionDep) -> list[MSATemplateRead]:
    rows = contract_library.list_contracts(session)
    default = _default_filename(session)
    return sorted((_read(row, default) for row in rows), key=lambda item: not item.is_default)


@router.get("/{filename}")
def get_template(filename: str, session: SessionDep) -> dict:
    return {"filename": filename, "content": _text(session, filename)}


@router.get("/{filename}/preview")
def preview_template(filename: str, session: SessionDep, client_id: UUID | None = None) -> dict:
    raw = _text(session, filename)
    client = session.get(Client, client_id) if client_id else _SAMPLE_CLIENT
    if client_id and client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    from app.services.document_service import _fill_msa_template

    defaults = current_defaults(session, organization_of(session)).msa_fields
    populated = _populate_msa_customer_fields(_fill_msa_template(raw, None, client, None, defaults=defaults), client)
    return {
        "filename": filename,
        "client": client.company_name if client else None,
        "is_sample": client_id is None,
        "content": populated,
    }


@router.post("/{filename}/rename", response_model=MSATemplateRead)
def rename_template(filename: str, payload: MSATemplateRename, session: SessionDep) -> MSATemplateRead:
    """Renames the contract: its title becomes the new name (without a ".md" ending); its file name stays."""
    row = _found(session, filename, archived=False)
    try:
        update = ContractUpdate(title=_title_from(payload.new_filename))
        row = contract_library.update_contract(session, row, update)
    except (ValidationError, RequestValidationError) as error:
        raise _refusal(error, {"title": "new_filename"}) from None
    return _read(row, _default_filename(session))


@router.post("", response_model=MSATemplateRead)
def create_template(payload: MSATemplateCreate, session: SessionDep) -> MSATemplateRead:
    """Creates a library MSA titled by the file name's stem, under that file name when it is free. A file name a live
    contract already has replaces that contract's text, as posting a template file replaced the file."""
    try:
        filename = sanitize_msa_filename(payload.filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    contract_library.adopt_files(session, organization_of(session))
    fields = {"title": "filename", "body_markdown": "content"}
    row = _row(session, filename, archived=False)
    try:
        if row is not None:
            row = contract_library.update_contract(session, row, ContractUpdate(body_markdown=payload.content))
        else:
            create = ContractCreate(title=Path(filename).stem, kind="msa", body_markdown=payload.content)
            row = contract_library.create_contract(session, create)
    except (ValidationError, RequestValidationError) as error:
        raise _refusal(error, fields) from None
    if row.filename != filename and not session.exec(select(ContractTemplate.id).where(
            _of_organization(row.organization_id), func.lower(ContractTemplate.filename) == filename.lower())).first():
        row.filename = filename  # the requested name is free: keep it, as the file would have been
        session.add(row)
        session.commit()
        session.refresh(row)
    return _read(row, _default_filename(session))


@router.delete("/{filename}")
def delete_template(filename: str, session: SessionDep) -> dict:
    """Deletes the contract when nothing names it; one a proposal or the workspace default names is archived."""
    row = _found(session, filename)
    name = row.filename
    status, _count = contract_library.delete_contract(session, row)
    return {"status": status, "filename": name}
