from fastapi import APIRouter, File, HTTPException, UploadFile

from app.services.import_service import extract_import_text

router = APIRouter(prefix="/imports", tags=["imports"])


@router.post("/extract-text")
def extract_text(file: UploadFile = File(...)) -> dict:
    try:
        text = extract_import_text(file.filename or "upload", file.file.read())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"filename": file.filename, "text": text}
