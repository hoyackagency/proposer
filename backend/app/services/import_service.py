import re
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PasswordType, PdfReader

TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".json", ".log"}
# A PDF brief (a proposal source) is read up to PDF_MAX_PAGES pages (defined below with the shared PDF helpers) and
# PDF_MAX_CHARS characters and cut there, so a hostile or huge file cannot hold a request (the upload is capped at 25 MB).
PDF_MAX_CHARS = 400_000
PDF_PASSWORD_MESSAGE = "This PDF is password-protected; remove the password or paste the text as a note"


def extract_import_text(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix == ".docx":
        return strip_nul_bytes(_docx_text(data)).strip()
    if suffix == ".pdf":
        return strip_nul_bytes(_pdf_brief_text(data)).strip()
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


def _pdf_brief_text(data: bytes) -> str:
    """The text of a PDF brief, pages joined by blank lines, cut at PDF_MAX_PAGES pages and PDF_MAX_CHARS characters.

    Unlike pdf_text (contract upload), a long brief is cut rather than refused, and a file with an empty user password
    (permissions only, common for solicitations) is read; one that opens only with a password is refused. Scanned
    pages without a text layer give no text, and the caller refuses an empty result."""
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
            raise ValueError(PDF_PASSWORD_MESSAGE)
        parts: list[str] = []
        size = 0
        for index, page in enumerate(reader.pages):
            if index >= PDF_MAX_PAGES or size >= PDF_MAX_CHARS:
                break
            text = (page.extract_text() or "").translate(_LIGATURES).strip()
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


# -- Contract upload (Phase 13, FB-22 / OD-3) -------------------------------------------------------------------------
# POST /imports/contract turns an uploaded contract into Markdown the contract library saves and the proposal renderers
# reflow into the proposal's styling. It stores nothing: the person reads and fixes the text before saving it.
# extract_import_text and _docx_text above serve /imports/extract-text, /imports/scan-proposal and proposal sources.

CONTRACT_SUFFIXES = (".docx", ".pdf", ".md", ".txt")
CONTRACT_MARKDOWN_SUFFIXES = {".md", ".markdown"}
CONTRACT_ACCEPTED_SUFFIXES = set(CONTRACT_SUFFIXES) | CONTRACT_MARKDOWN_SUFFIXES
CONTRACT_MAX_BYTES = 25 * 1024 * 1024
# The contract body limit of the contract library (13-02, contract_library.BODY_MAX_CHARS); the same number here.
CONTRACT_MAX_CHARS = 300_000
TITLE_MAX_CHARS = 120
PDF_MAX_PAGES = 300
PDF_WARNING = "This text was read from a PDF. Check the headings and numbering before saving."


@dataclass
class ContractExtract:
    title_suggestion: str
    body_markdown: str
    source_filename: str
    warnings: list[str] = field(default_factory=list)
    characters: int = 0


class ContractTooLong(ValueError):
    pass


def contract_markdown(filename: str, data: bytes) -> ContractExtract:
    """The uploaded contract as Markdown, with a suggested name. ValueError when the file cannot be read."""
    suffix = Path(filename).suffix.lower()
    stem = Path(filename).stem.strip() or "Contract"
    warnings: list[str] = []
    title = ""
    if suffix == ".docx":
        title, body = _docx_markdown(data)
    elif suffix == ".pdf":
        title, body = _pdf_markdown(pdf_pages(data))
        warnings.append(PDF_WARNING)
    elif suffix in CONTRACT_MARKDOWN_SUFFIXES or suffix == ".txt":
        body = _decode_text(data)
    else:
        raise ValueError(f"Unsupported file type: {filename}. Upload a {', '.join(CONTRACT_SUFFIXES)} file.")
    body = strip_nul_bytes(body).strip()
    if not body:
        raise ValueError("The file has no readable text.")
    if len(body) > CONTRACT_MAX_CHARS:
        raise ContractTooLong(
            f"The contract text is {len(body):,} characters; the limit is {CONTRACT_MAX_CHARS:,}. "
            "Split it into separate contracts."
        )
    if not title and suffix != ".txt":
        title = next((line[2:].strip() for line in body.splitlines() if line.startswith("# ")), "")
    title = (title or stem)[:TITLE_MAX_CHARS].strip()
    return ContractExtract(title, body, filename, warnings, len(body))


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


_HEADING_LEVEL = re.compile(r"^heading (\d)$")
_MANUAL_NUMBER = re.compile(r"^(\(?\d+(\.\d+)*[.)]|\(?[a-z][.)]|\(?[ivx]+[.)])\s", re.IGNORECASE)


def _docx_markdown(data: bytes) -> tuple[str, str]:
    try:
        document = Document(BytesIO(data))
    except Exception as exc:
        raise ValueError("The file could not be read as a Word document.") from exc
    blocks = list(_iter_block_items(document))
    has_title = any(isinstance(b, Paragraph) and _style_name(b) == "title" and b.text.strip() for b in blocks)
    title = ""
    first_heading = ""
    parts: list[str] = []
    list_run: list[str] = []

    def flush_list() -> None:
        if list_run:
            parts.append("\n".join(list_run))
            list_run.clear()

    for block in blocks:
        if isinstance(block, Table):
            flush_list()
            table = _table_markdown(block)
            if table:
                parts.append(table)
            continue
        text = block.text.strip()
        if not text:
            continue
        style = _style_name(block)
        level = _heading_level(style, has_title)
        if level:
            flush_list()
            plain = " ".join(text.split())
            if style == "title" and not title:
                title = plain
            elif level and not first_heading and style == "heading 1":
                first_heading = plain
            parts.append(f"{'#' * level} {plain}")
            continue
        marker = _list_marker(block, style)
        line = _runs_markdown(block)
        if marker:
            if not (marker != "- " and _MANUAL_NUMBER.match(line)):
                line = marker + line
            list_run.append(line)
            continue
        flush_list()
        parts.append(line)
    flush_list()
    return title or first_heading, "\n\n".join(parts)


def _style_name(paragraph: Paragraph) -> str:
    try:
        return (paragraph.style.name or "").strip().lower() if paragraph.style is not None else ""
    except (AttributeError, KeyError, ValueError):
        return ""


def _heading_level(style: str, has_title: bool) -> int:
    if style == "title":
        return 1
    match = _HEADING_LEVEL.match(style)
    if not match:
        return 0
    level = int(match.group(1)) + (1 if has_title else 0)
    return max(1, min(level, 3))


def _list_marker(paragraph: Paragraph, style: str) -> str:
    if style.startswith("list number"):
        return "1. "
    if style.startswith("list bullet"):
        return "- "
    ppr = paragraph._p.pPr
    num_pr = ppr.numPr if ppr is not None else None
    if num_pr is None:
        return ""
    return "1. " if _numbering_format(paragraph, num_pr) not in ("bullet", "none", "") else "- "


def _numbering_format(paragraph: Paragraph, num_pr) -> str:
    """The numFmt of a w:numPr paragraph ("bullet", "decimal", ...); "" when it cannot be resolved."""
    try:
        num_id = num_pr.numId.val
        ilvl = num_pr.ilvl.val if num_pr.ilvl is not None else 0
        numbering = paragraph.part.numbering_part.element
        num = next(n for n in numbering.findall(qn("w:num")) if n.get(qn("w:numId")) == str(num_id))
        abstract_id = num.find(qn("w:abstractNumId")).get(qn("w:val"))
        abstract = next(
            a for a in numbering.findall(qn("w:abstractNum")) if a.get(qn("w:abstractNumId")) == abstract_id
        )
        lvl = next(lv for lv in abstract.findall(qn("w:lvl")) if lv.get(qn("w:ilvl")) == str(ilvl))
        return lvl.find(qn("w:numFmt")).get(qn("w:val")) or ""
    except (AttributeError, KeyError, NotImplementedError, StopIteration, ValueError):
        return ""


def _runs_markdown(paragraph: Paragraph) -> str:
    """The paragraph's text with bold runs as **text** (adjacent bold runs merged, spaces kept outside the markers)."""
    pieces: list[tuple[bool, str]] = []
    for run in paragraph.runs:
        if not run.text:
            continue
        bold = bool(run.bold)
        if pieces and pieces[-1][0] == bold:
            pieces[-1] = (bold, pieces[-1][1] + run.text)
        else:
            pieces.append((bold, run.text))
    if not pieces:
        return " ".join(paragraph.text.split())
    out: list[str] = []
    for bold, text in pieces:
        if bold and text.strip():
            lead = text[: len(text) - len(text.lstrip())]
            trail = text[len(text.rstrip()):]
            out.append(f"{lead}**{text.strip()}**{trail}")
        else:
            out.append(text)
    return " ".join("".join(out).split())


def _table_markdown(table: Table) -> str:
    rows: list[list[str]] = []
    for row in table.rows:
        cells = [" ".join(cell.text.split()).replace("|", "\\|") for cell in row.cells]
        if any(cells):
            rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(lines)


# -- PDF text (shared: Phase 14 setup autofill reads uploaded PDFs through pdf_text too) ------------------------------

_LIGATURES = str.maketrans({"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
                            "\ufb05": "st", "\ufb06": "st"})


def pdf_pages(data: bytes, *, max_pages: int = PDF_MAX_PAGES) -> list[str]:
    """The text layer of each page of a PDF (ligatures spelled out). ValueError with a plain message when the PDF is
    unreadable, encrypted, longer than max_pages (checked before any text is extracted) or has no text at all."""
    try:
        reader = PdfReader(BytesIO(data))
        encrypted = reader.is_encrypted
    except Exception as exc:  # pypdf raises many types on a damaged file; the message stays plain
        raise ValueError("The file could not be read as a PDF.") from exc
    if encrypted:
        raise ValueError("This PDF is encrypted (password protected). Remove the password, or upload the Word file.")
    try:
        count = len(reader.pages)
    except Exception as exc:
        raise ValueError("The file could not be read as a PDF.") from exc
    if count > max_pages:
        raise ValueError(f"This PDF has {count} pages; the limit is {max_pages} pages.")
    try:
        pages = [strip_nul_bytes(page.extract_text() or "").translate(_LIGATURES) for page in reader.pages]
    except Exception as exc:
        raise ValueError("The file could not be read as a PDF.") from exc
    if not any(page.strip() for page in pages):
        raise ValueError("This PDF has no selectable text. Upload the Word file or paste the text.")
    return pages


def pdf_text(data: bytes, *, max_pages: int = PDF_MAX_PAGES) -> str:
    """The PDF's text, pages joined with blank lines. Shared helper: the contract upload (Phase 13) and the setup
    autofill (Phase 14) both read uploaded PDFs through it. Raises ValueError with a plain message (see pdf_pages)."""
    return "\n\n".join(page.strip() for page in pdf_pages(data, max_pages=max_pages)).strip()


_PAGE_FURNITURE = re.compile(r"^(?:page\s+)?[-\u2013\s]*\d{1,4}[-\u2013\s]*(?:(?:of|/)\s*\d{1,4})?$", re.IGNORECASE)
_NUMBERED_HEADING = re.compile(r"^(?:\d+(?:\.\d+)*\.?|ARTICLE\s+[0-9IVXLC]+[.:]?|SECTION\s+\d+(?:\.\d+)*[.:]?)\s*\S")
_LIST_ITEM = re.compile(r"^(?:[-\u2022\u25aa*]\s+|\(?[a-z0-9]{1,3}[.)]\s+)", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?:;][\"')\u201d\u2019]?$")
_HEADING_MAX = 80


def _pdf_markdown(pages: list[str]) -> tuple[str, str]:
    """PDF page texts as Markdown: page numbers dropped, wrapped lines joined into paragraphs, the first line the
    title, numbered article lines and short all-capitals lines headings. The caller adds a check-the-result warning."""
    items: list[str | None] = []  # a line, "" for a blank line, None for a page boundary
    for index, page in enumerate(pages):
        if index:
            items.append(None)
        for raw in page.splitlines():
            line = " ".join(raw.split())
            if line and _PAGE_FURNITURE.match(line):
                continue
            items.append(line)

    def next_line(start: int) -> str:
        for item in items[start:]:
            if item:
                return item
            if item == "":
                return ""
        return ""

    title = ""
    blocks: list[str] = []
    paragraph: list[str] = []
    after_page = False

    def close() -> None:
        if paragraph:
            blocks.append(_join_wrapped(paragraph))
            paragraph.clear()

    for index, line in enumerate(items):
        if line is None:
            after_page = True
            continue
        if not line:
            close()
            after_page = False
            continue
        following = next_line(index + 1)
        if not title and not blocks and not paragraph and len(line) <= TITLE_MAX_CHARS:
            title = line
            blocks.append(f"# {line}")
            after_page = False
            continue
        if paragraph and _continues(paragraph[-1], line, following, after_page):
            paragraph.append(line)
            after_page = False
            continue
        close()
        after_page = False
        if _pdf_heading(line, following):
            blocks.append(f"## {line}")
            continue
        if _LIST_ITEM.match(line) and line[0] in "-\u2022\u25aa*":
            line = "- " + line[1:].lstrip()
        paragraph.append(line)
    close()
    return title, "\n\n".join(blocks)


def _pdf_heading(line: str, following: str) -> bool:
    """A numbered article line ("1. Definitions", "ARTICLE 2", "Section 3.1 Fees") or a short all-capitals line."""
    if len(line) > _HEADING_MAX or (following and following[0].islower()):
        return False  # long lines and lines whose sentence wraps onto the next line are body text
    words = line.split()
    if _NUMBERED_HEADING.match(line):
        return len(words) <= 3 or (len(words) <= 10 and not _SENTENCE_END.search(line) and not line.endswith(","))
    letters = [c for c in line if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters) and len(line) <= 60


def _continues(previous: str, line: str, following: str, after_page: bool) -> bool:
    if _SENTENCE_END.search(previous):
        return False
    if line[0].islower():
        return True
    return not (after_page or _LIST_ITEM.match(line) or _pdf_heading(line, following))


def _join_wrapped(lines: list[str]) -> str:
    text = lines[0]
    for line in lines[1:]:
        text = text + line if text.endswith("-") and line[:1].islower() else f"{text} {line}"
    return text
