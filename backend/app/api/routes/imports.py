from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel

from app.services.import_service import (
    CONTRACT_ACCEPTED_SUFFIXES,
    CONTRACT_SUFFIXES,
    contract_markdown,
    extract_import_text,
)
from app.services.upload_guard import MAX_UPLOAD_BYTES, run_parse_worker

router = APIRouter(prefix="/imports", tags=["imports"])


class ContractExtractOut(BaseModel):
    title_suggestion: str
    body_markdown: str
    source_filename: str
    warnings: list[str]
    characters: int


def _read_upload(file: UploadFile) -> bytes:
    """The upload's bytes, refused (413) past MAX_UPLOAD_BYTES without reading the rest."""
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="The file is larger than 25 MB. Upload a smaller file.")
    return data


@router.post("/contract", response_model=ContractExtractOut)
def extract_contract(file: UploadFile = File(...)) -> ContractExtractOut:
    """An uploaded contract (.docx, .pdf, .md or .txt) as Markdown with a suggested name. Stores nothing.

    The person reads and fixes the text, then saves it to the contract library. The text is never logged.
    """
    filename = Path(file.filename or "upload").name
    data = _read_upload(file)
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
    data = _read_upload(file)
    try:
        text = extract_import_text(file.filename or "upload", data)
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
    data = _read_upload(file)
    try:
        text = extract_import_text(filename, data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not text.strip():
        raise HTTPException(status_code=400, detail=f"{filename} contained no readable text.")
    refusal = "This proposal is too long or has too many headings or figures. Scan a smaller section."
    if len(text) > 400_000:
        raise HTTPException(422, refusal)
    try:
        result = run_parse_worker(text.encode("utf-8"), {"mode": "scan", "max_chars": 400_000},
                                  too_complex=refusal, not_now="Cannot scan this proposal right now.")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if "report" not in result:
        raise HTTPException(422, refusal)
    return {"filename": filename, "report": result["report"]}
