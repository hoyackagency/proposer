from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel

from app.services.import_scan_service import scan_proposal_text
from app.services.import_service import (
    CONTRACT_ACCEPTED_SUFFIXES,
    CONTRACT_MAX_BYTES,
    CONTRACT_SUFFIXES,
    contract_markdown,
    extract_import_text,
)

router = APIRouter(prefix="/imports", tags=["imports"])


class ContractExtractOut(BaseModel):
    title_suggestion: str
    body_markdown: str
    source_filename: str
    warnings: list[str]
    characters: int


@router.post("/contract", response_model=ContractExtractOut)
def extract_contract(file: UploadFile = File(...)) -> ContractExtractOut:
    """An uploaded contract (.docx, .pdf, .md or .txt) as Markdown with a suggested name. Stores nothing.

    The person reads and fixes the text, then saves it to the contract library. The text is never logged.
    """
    filename = Path(file.filename or "upload").name
    data = file.file.read(CONTRACT_MAX_BYTES + 1)
    if len(data) > CONTRACT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="The file is larger than 25 MB. Upload a smaller file.")
    if Path(filename).suffix.lower() not in CONTRACT_ACCEPTED_SUFFIXES:
        raise HTTPException(
            status_code=415,
            detail=f"This file type cannot be uploaded as a contract. Upload a {', '.join(CONTRACT_SUFFIXES)} file.",
        )
    try:
        extract = contract_markdown(filename, data)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return ContractExtractOut(**asdict(extract))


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
