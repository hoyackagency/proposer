from fastapi import APIRouter, HTTPException

from app.schemas.msa_template import MSATemplateCreate, MSATemplateRead
from app.services.msa_template_service import delete_msa_template, list_msa_templates, read_msa_template, save_msa_template

router = APIRouter(prefix="/msa-templates", tags=["msa-templates"])


@router.get("", response_model=list[MSATemplateRead])
def list_templates() -> list[MSATemplateRead]:
    return list_msa_templates()


@router.get("/{filename}")
def get_template(filename: str) -> dict:
    try:
        return {"filename": filename, "content": read_msa_template(filename)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("", response_model=MSATemplateRead)
def create_template(payload: MSATemplateCreate) -> MSATemplateRead:
    try:
        return save_msa_template(payload.filename, payload.content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{filename}")
def delete_template(filename: str) -> dict:
    try:
        delete_msa_template(filename)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="MSA template not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "deleted", "filename": filename}
