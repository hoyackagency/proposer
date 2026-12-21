from io import BytesIO
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader
from pypdf import PasswordType

TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".json", ".log"}
# A PDF brief is read up to these caps, so a hostile or huge file cannot hold a request (the upload is capped at 25 MB).
PDF_MAX_PAGES = 300
PDF_MAX_CHARS = 400_000
PDF_PASSWORD_MESSAGE = "This PDF is password-protected; remove the password or paste the text as a note"


def extract_import_text(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix == ".docx":
        return strip_nul_bytes(_docx_text(data)).strip()
    if suffix == ".pdf":
        return strip_nul_bytes(_pdf_text(data)).strip()
    if suffix in TEXT_EXTENSIONS:
        return strip_nul_bytes(data.decode("utf-8", errors="replace")).strip()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Unsupported file type: {filename}. Import .pdf, .docx or plain-text files.") from exc
    if "\x00" in text:
        raise ValueError(f"Unsupported file type: {filename}. Import .pdf, .docx or plain-text files.")
    return text.strip()


def strip_nul_bytes(value: str) -> str:
    return value.replace("\x00", "")


def _pdf_text(data: bytes) -> str:
    """The text of a PDF, pages joined by blank lines, at most PDF_MAX_PAGES pages and PDF_MAX_CHARS characters.

    A file that opens only with a password is refused; one with an empty user password (permissions only) is read.
    Scanned pages without a text layer give no text, and the caller refuses an empty result."""
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
            raise ValueError(PDF_PASSWORD_MESSAGE)
        parts: list[str] = []
        size = 0
        for index, page in enumerate(reader.pages):
            if index >= PDF_MAX_PAGES or size >= PDF_MAX_CHARS:
                break
            text = (page.extract_text() or "").strip()
            if text:
                size += len(text) + (2 if parts else 0)
                parts.append(text)
    except ValueError as exc:
        if str(exc) == PDF_PASSWORD_MESSAGE:
            raise
        raise ValueError("Could not read the PDF") from None
    except Exception:  # pypdf raises many types for a damaged or hostile file; none is a server error
        raise ValueError("Could not read the PDF") from None
    return "\n\n".join(parts)[:PDF_MAX_CHARS]


def _docx_text(data: bytes) -> str:
    try:
        document = Document(BytesIO(data))
    except Exception as exc:
        raise ValueError(f"Could not read the Word document: {exc}") from exc
    parts: list[str] = []
    for block in _iter_block_items(document):
        if isinstance(block, Paragraph):
            if block.text.strip():
                parts.append(block.text.strip())
        else:
            for row in block.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if any(cells):
                    parts.append(" | ".join(cells))
    return "\n\n".join(parts)


def _iter_block_items(document: Document):
    for child in document.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, document)
        elif child.tag == qn("w:tbl"):
            yield Table(child, document)
