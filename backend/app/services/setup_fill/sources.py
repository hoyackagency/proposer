"""Bound setup sources before the isolated structured reply parser reads them."""
import hashlib
from pathlib import Path

from app.services import import_service
from app.services.upload_guard import MAX_UPLOAD_BYTES, TextTooLong, decode_utf8_text
from fastapi import HTTPException

MAX_CHARS = 300_000


def text_of(filename: str, data: bytes) -> tuple[str, str, int]:
    """Return text, the original upload digest and the extracted character count."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Upload or paste a reply of at most 25 MB.")
    suffix = Path(filename).suffix.lower()
    if suffix == ".xlsx":
        raise HTTPException(415, "Save the sheet as CSV and upload that.")
    try:
        if suffix == ".pdf":
            # A brief can be truncated. A reply must be complete, with all consent fields intact.
            text = import_service.pdf_text(data, max_chars=MAX_CHARS)
        elif suffix == ".docx":
            text = import_service.extract_import_text(filename, data)
        elif suffix in {".md", ".txt", ".csv"}:
            # Refuse a damaged encoding instead of silently replacing characters in names or terms.
            text = decode_utf8_text(data)
        else:
            raise HTTPException(415, "Upload a .md, .txt, .docx, .pdf or .csv file.")
        if len(text) > MAX_CHARS:
            raise TextTooLong(MAX_CHARS)
    except TextTooLong:
        raise HTTPException(422, f"Limit each reply to {MAX_CHARS:,} characters.") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return text, hashlib.sha256(data).hexdigest(), len(text)


def html_text(html: str) -> str:
    """Visible page text only. Call in the resource-limited reader for external pages."""
    from app.services.setup_fill.brand import read_identity

    return read_identity(html, "").text
