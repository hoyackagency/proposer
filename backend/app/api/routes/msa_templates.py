from uuid import UUID

from fastapi import APIRouter, HTTPException

from app.api.deps import SessionDep
from app.core.tenancy import organization_of
from app.models import Client
from app.schemas.msa_template import MSATemplateCreate, MSATemplateRead, MSATemplateRename
from app.services.defaults_snapshot import current_defaults
from app.services.document_service import _populate_msa_customer_fields
from app.services.settings_store import get_org_settings
from app.services.msa_template_service import (
    delete_msa_template,
    list_msa_templates,
    read_msa_template,
    rename_msa_template,
    save_msa_template,
)

router = APIRouter(prefix="/msa-templates", tags=["msa-templates"])


def _default(session: SessionDep) -> str:
    """The organization's default MSA template: protected from delete and rename, marked in the list."""
    return get_org_settings(session, None).contract.default_msa_template

_SAMPLE_CLIENT = Client(
    company_name="Sample Client, Inc.",
    address="123 Example Street, Suite 100, San Antonio TX 78205",
)


@router.get("", response_model=list[MSATemplateRead])
def list_templates(session: SessionDep) -> list[MSATemplateRead]:
    return list_msa_templates(organization_of(session), default=_default(session))


@router.get("/{filename}")
def get_template(filename: str, session: SessionDep) -> dict:
    try:
        return {"filename": filename, "content": read_msa_template(filename, organization_of(session))}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{filename}/preview")
def preview_template(filename: str, session: SessionDep, client_id: UUID | None = None) -> dict:
    try:
        raw = read_msa_template(filename, organization_of(session))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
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
    try:
        return rename_msa_template(filename, payload.new_filename, organization_of(session),
                                   default=_default(session))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="MSA template not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("", response_model=MSATemplateRead)
def create_template(payload: MSATemplateCreate, session: SessionDep) -> MSATemplateRead:
    try:
        return save_msa_template(payload.filename, payload.content, organization_of(session), default=_default(session))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{filename}")
def delete_template(filename: str, session: SessionDep) -> dict:
    try:
        delete_msa_template(filename, organization_of(session), default=_default(session))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="MSA template not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "deleted", "filename": filename}
