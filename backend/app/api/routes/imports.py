from fastapi import APIRouter, File, HTTPException, UploadFile

from app.services.import_scan_service import scan_proposal_text
from app.services.import_service import extract_import_text

router = APIRouter(prefix="/imports", tags=["imports"])


@router.post("/extract-text")
def extract_text(file: UploadFile = File(...)) -> dict:
    try:
        text = extract_import_text(file.filename or "upload", file.file.read())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"filename": file.filename, "text": text}


@router.post("/scan-proposal")
def scan_proposal(file: UploadFile = File(...)) -> dict:
    """Scan a normalized proposal into an importable report. Writes nothing.

    Review the report before posting it to /proposals/import -- in particular
    ``flagged_figures`` (money restated in narrative prose, which will contradict
    recomputed pricing) and ``unmapped`` (headings the scanner did not recognize).
    """
    filename = file.filename or "upload"
    try:
        text = extract_import_text(filename, file.file.read())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not text.strip():
        raise HTTPException(status_code=400, detail=f"{filename} contained no readable text.")
    return {"filename": filename, "report": scan_proposal_text(text).as_dict()}
