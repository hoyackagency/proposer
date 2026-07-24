from io import BytesIO
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".json", ".log"}


def extract_import_text(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix == ".docx":
        return strip_nul_bytes(_docx_text(data)).strip()
    if suffix in TEXT_EXTENSIONS:
        return strip_nul_bytes(data.decode("utf-8", errors="replace")).strip()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Unsupported file type: {filename}. Import .docx or plain-text files.") from exc
    if "\x00" in text:
        raise ValueError(f"Unsupported file type: {filename}. Import .docx or plain-text files.")
    return text.strip()


def strip_nul_bytes(value: str) -> str:
    return value.replace("\x00", "")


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
