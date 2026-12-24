import re
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from app.services.pdf_worker import LIGATURES as _LIGATURES
from app.services import upload_guard
from app.services.upload_guard import (
    MAX_UPLOAD_BYTES,
    PDF_MAX_PAGES,
    WORD_TOO_MANY_STYLES,
    WORD_UNREADABLE,
    CellCount,
    TextBudget,
    TextTooLong,
    UploadRejected,
    check_docx,
    docx_table_rows,
    iter_docx_blocks,
    pdf_page_texts,
    read_word,
    run_pdf_worker,
    scan_docx_parts,
)

TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".json", ".log"}
# Limit the decoded result in the API even when the source archive is small.
IMPORT_MAX_CHARS = 2_000_000
# A PDF brief (a proposal source) is read up to PDF_MAX_PAGES pages and PDF_MAX_CHARS characters and cut there; the
# contract upload and pdf_text refuse past those limits instead. Either way pypdf runs only in upload_guard's child
# process, so a hostile or huge file cannot hold or grow a request (the upload is capped at 25 MB).
PDF_MAX_CHARS = 400_000
PDF_PASSWORD_MESSAGE = "This PDF is password-protected; remove the password or paste the text as a note"


def extract_import_text(filename: str, data: bytes) -> str:
    """The text of an uploaded .docx, .pdf or plain-text file (/imports/extract-text, /imports/scan-proposal, proposal
    document sources). ValueError with a plain message when it cannot be read or is past a limit (upload_guard)."""
    suffix = Path(filename).suffix.lower()
    if suffix == ".docx":
        return strip_nul_bytes(read_word(data, mode="docx_text", max_chars=IMPORT_MAX_CHARS)["text"]).strip()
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
    """Without what the database refuses: NUL, and half of a character pair (an emoji cut in two)."""
    return value.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")


def _pdf_brief_text(data: bytes) -> str:
    """The text of a PDF brief, pages joined by blank lines, cut at PDF_MAX_PAGES pages and PDF_MAX_CHARS characters.

    Unlike pdf_text (contract upload), a long brief is cut rather than refused, and a file with an empty user password
    (permissions only, common for solicitations) is read; one that opens only with a password is refused. Scanned
    pages without a text layer give no text, and the caller refuses an empty result. pypdf runs in upload_guard's
    limited child process (mode "brief"); a file past its memory, CPU or decoded-content limits is refused."""
    result = run_pdf_worker(data, mode="brief", max_pages=PDF_MAX_PAGES, max_chars=PDF_MAX_CHARS)
    if result.get("error") == "password":
        raise ValueError(PDF_PASSWORD_MESSAGE)
    text = result.get("text")
    if isinstance(text, str):
        return text[:PDF_MAX_CHARS]
    raise ValueError("Could not read the PDF")


def open_docx(data: bytes):
    """The python-docx Document for uploaded bytes, after upload_guard.check_docx has bounded what it can unpack and
    upload_guard.scan_docx_parts how many elements it can build. Called only in the parse child (parse_worker.py):
    the API process reads Word files through upload_guard.read_word."""
    check_docx(data)
    scan_docx_parts(data)
    try:
        return Document(BytesIO(data))
    except Exception as exc:  # python-docx and lxml raise many types on a damaged file; the message stays plain
        raise UploadRejected(WORD_UNREADABLE) from exc


# The Word walks below run in the parse child (parse_worker.py, mode docx_text and docx_markdown), never in the API
# process: extract_import_text and contract_markdown reach them through upload_guard.read_word.


def _docx_text(data: bytes, *, max_chars: int = IMPORT_MAX_CHARS) -> str:
    document = open_docx(data)
    budget = TextBudget(max_chars)
    cells = CellCount()
    parts: list[str] = []
    try:
        for block in iter_docx_blocks(document):
            if isinstance(block, Paragraph):
                text = budget.add(block.text).strip()
                if text:
                    parts.append(text)
            else:
                for row in docx_table_rows(block, budget=budget, cells=cells):
                    texts = [text.strip() for text in row]
                    if any(texts):
                        parts.append(" | ".join(texts))
    except UploadRejected:
        raise
    except Exception as exc:  # malformed XML values (a non-numeric gridSpan, ...) surface while walking
        raise UploadRejected(WORD_UNREADABLE) from exc
    return "\n\n".join(parts)


# -- Contract upload (Phase 13, FB-22 / OD-3) -------------------------------------------------------------------------
# POST /imports/contract turns an uploaded contract into Markdown the contract library saves and the proposal renderers
# reflow into the proposal's styling. It stores nothing: the person reads and fixes the text before saving it.
# extract_import_text and _docx_text above serve /imports/extract-text, /imports/scan-proposal and proposal sources;
# every path reads Word files and PDFs only through upload_guard's bounds.

CONTRACT_SUFFIXES = (".docx", ".pdf", ".md", ".txt")
CONTRACT_MARKDOWN_SUFFIXES = {".md", ".markdown"}
CONTRACT_ACCEPTED_SUFFIXES = set(CONTRACT_SUFFIXES) | CONTRACT_MARKDOWN_SUFFIXES
CONTRACT_MAX_BYTES = MAX_UPLOAD_BYTES
# The contract body limit of the contract library (13-02, contract_library.BODY_MAX_CHARS); the same number here.
CONTRACT_MAX_CHARS = 300_000
# Text read out of a contract .docx or .pdf before it becomes Markdown: twice the body limit, so whitespace and page
# numbers the Markdown drops never cause a refusal, while a file far past the limit stops being read early.
CONTRACT_READ_MAX_CHARS = 2 * CONTRACT_MAX_CHARS
TITLE_MAX_CHARS = 120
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
        title, body = _read_contract(_docx_contract_markdown, data)
    elif suffix == ".pdf":
        title, body = _read_contract(_pdf_contract_markdown, data)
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


def _read_contract(reader, data: bytes) -> tuple[str, str]:
    """reader(data, max_chars=CONTRACT_READ_MAX_CHARS), with a text past that limit refused as ContractTooLong."""
    try:
        return reader(data, max_chars=CONTRACT_READ_MAX_CHARS)
    except TextTooLong as exc:
        raise ContractTooLong(
            f"The contract text is longer than the {CONTRACT_MAX_CHARS:,}-character limit. "
            "Split it into separate contracts."
        ) from exc


def _docx_contract_markdown(data: bytes, *, max_chars: int) -> tuple[str, str]:
    """A contract .docx as (title, Markdown), read by _docx_markdown in the parse child (upload_guard.read_word)."""
    result = read_word(data, mode="docx_markdown", max_chars=max_chars)
    return result["title"], result["body"]


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


_HEADING_LEVEL = re.compile(r"^heading (\d)$")
_MANUAL_NUMBER = re.compile(r"^(\(?\d+(\.\d+)*[.)]|\(?[a-z][.)]|\(?[ivx]+[.)])\s", re.IGNORECASE)


def _docx_markdown(data: bytes, *, max_chars: int = CONTRACT_READ_MAX_CHARS) -> tuple[str, str]:
    document = open_docx(data)
    try:
        return _docx_blocks_markdown(document, TextBudget(max_chars))
    except UploadRejected:
        raise
    except Exception as exc:  # malformed XML values (a non-numeric gridSpan, ...) surface while walking
        raise UploadRejected(WORD_UNREADABLE) from exc


def _docx_blocks_markdown(document, budget: TextBudget) -> tuple[str, str]:
    """The walk behind _docx_markdown, bounded by upload_guard (blocks, rows, cells) and by budget (text read)."""
    styles = _StyleNames(document)
    numbering = _Numbering(document)
    cells = CellCount()
    blocks = list(iter_docx_blocks(document))
    has_title = any(isinstance(b, Paragraph) and styles.name(b) == "title" and b.text.strip() for b in blocks)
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
            table = _table_markdown(docx_table_rows(block, budget=budget, cells=cells))
            if table:
                parts.append(table)
            continue
        text = budget.add(block.text).strip()
        if not text:
            continue
        style = styles.name(block)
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
        marker = _list_marker(block, style, numbering)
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


class _StyleNames:
    """Paragraph style names (lower-case) by style id, read once per document.

    Same answer as python-docx's ``paragraph.style.name``, which looks the id up with an XPath query over every style
    for every paragraph (a document with many paragraphs and many styles took that many times both) and fails on an
    id holding a quote: the first style with the id, when it is a paragraph style, else the last default paragraph
    style, else no name.
    """

    def __init__(self, document):
        self._by_id: dict[str, tuple[str | None, str]] = {}
        self._default = ""
        try:
            styles = document.styles.element
        except Exception:  # noqa: BLE001 - no readable styles part: every paragraph reads as unstyled
            return
        for count, style in enumerate(styles.iterchildren(qn("w:style")), 1):
            if count > upload_guard.DOCX_MAX_STYLES:
                raise UploadRejected(WORD_TOO_MANY_STYLES)
            kind = style.get(qn("w:type"))
            name_element = style.find(qn("w:name"))
            name = (name_element.get(qn("w:val")) or "") if name_element is not None else ""
            name = name.strip().lower()
            style_id = style.get(qn("w:styleId"))
            if style_id is not None and style_id not in self._by_id:
                self._by_id[style_id] = (kind, name)
            if kind == "paragraph" and style.get(qn("w:default")) in ("1", "true", "on"):
                self._default = name

    def name(self, paragraph: Paragraph) -> str:
        try:
            style_id = paragraph._p.style
        except (AttributeError, KeyError, ValueError):
            return ""
        found = self._by_id.get(style_id) if style_id is not None else None
        if found is None or found[0] != "paragraph":
            return self._default
        return found[1]


def _heading_level(style: str, has_title: bool) -> int:
    if style == "title":
        return 1
    match = _HEADING_LEVEL.match(style)
    if not match:
        return 0
    level = int(match.group(1)) + (1 if has_title else 0)
    return max(1, min(level, 3))


def _list_marker(paragraph: Paragraph, style: str, numbering: "_Numbering") -> str:
    if style.startswith("list number"):
        return "1. "
    if style.startswith("list bullet"):
        return "- "
    ppr = paragraph._p.pPr
    num_pr = ppr.numPr if ppr is not None else None
    if num_pr is None:
        return ""
    return "1. " if numbering.format(num_pr) not in ("bullet", "none", "") else "- "


class _Numbering:
    """The document's list numbering (numbering.xml) indexed once, read on the first list paragraph.

    format() gives the same answer as a search of numbering.xml per paragraph (the first w:num with the id, its
    abstract numbering, the first w:lvl at the level), without rescanning the part for every list paragraph.
    """

    def __init__(self, document):
        self._document = document
        self._nums: dict[str, str | None] | None = None
        self._levels: dict[str, dict[str, str | None]] = {}

    def _load(self) -> dict[str, str | None]:
        if self._nums is not None:
            return self._nums
        self._nums = {}
        try:
            numbering = self._document.part.numbering_part.element
        except (AttributeError, KeyError, NotImplementedError, ValueError):
            return self._nums
        for count, num in enumerate(numbering.iterchildren(qn("w:num")), 1):
            if count > upload_guard.DOCX_MAX_LISTS:
                raise UploadRejected(WORD_TOO_MANY_STYLES)
            num_id = num.get(qn("w:numId"))
            abstract = num.find(qn("w:abstractNumId"))
            if num_id is not None and num_id not in self._nums:
                self._nums[num_id] = abstract.get(qn("w:val")) if abstract is not None else None
        for count, abstract in enumerate(numbering.iterchildren(qn("w:abstractNum")), 1):
            if count > upload_guard.DOCX_MAX_LISTS:
                raise UploadRejected(WORD_TOO_MANY_STYLES)
            abstract_id = abstract.get(qn("w:abstractNumId"))
            if abstract_id is None or abstract_id in self._levels:
                continue
            levels: dict[str, str | None] = {}
            for lvl in abstract.iterchildren(qn("w:lvl")):
                fmt = lvl.find(qn("w:numFmt"))
                levels.setdefault(lvl.get(qn("w:ilvl")), (fmt.get(qn("w:val")) or "") if fmt is not None else None)
            self._levels[abstract_id] = levels
        return self._nums

    def format(self, num_pr) -> str:
        """The numFmt of a w:numPr paragraph ("bullet", "decimal", ...); "" when it cannot be resolved."""
        try:
            num_id = str(num_pr.numId.val)
            ilvl = str(num_pr.ilvl.val if num_pr.ilvl is not None else 0)
        except (AttributeError, KeyError, ValueError):
            return ""
        abstract_id = self._load().get(num_id)
        if abstract_id is None:
            return ""
        return self._levels.get(abstract_id, {}).get(ilvl) or ""


def _runs_markdown(paragraph: Paragraph) -> str:
    """The paragraph's text with bold runs as **text** (adjacent bold runs merged, spaces kept outside the markers)."""
    pieces: list[tuple[bool, list[str]]] = []  # run texts gathered per piece and joined once (no repeated copying)
    for run in paragraph.runs:
        text = run.text
        if not text:
            continue
        bold = bool(run.bold)
        if pieces and pieces[-1][0] == bold:
            pieces[-1][1].append(text)
        else:
            pieces.append((bold, [text]))
    if not pieces:
        return " ".join(paragraph.text.split())
    out: list[str] = []
    for bold, texts in pieces:
        text = "".join(texts)
        if bold and text.strip():
            lead = text[: len(text) - len(text.lstrip())]
            trail = text[len(text.rstrip()):]
            out.append(f"{lead}**{text.strip()}**{trail}")
        else:
            out.append(text)
    return " ".join("".join(out).split())


def _table_markdown(table_rows: list[list[str]]) -> str:
    """A table's rows (upload_guard.docx_table_rows) as a Markdown table; "" when every cell is empty."""
    rows: list[list[str]] = []
    for row in table_rows:
        cells = [" ".join(text.split()).replace("|", "\\|") for text in row]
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
# _LIGATURES (imported from pdf_worker, the one copy) spells out U+FB00-FB06 in contract and brief text alike.


def pdf_pages(data: bytes, *, max_pages: int = PDF_MAX_PAGES, max_chars: int = PDF_MAX_CHARS) -> list[str]:
    """The text layer of each page of a PDF (ligatures spelled out). ValueError with a plain message when the PDF is
    unreadable, encrypted, longer than max_pages (checked before any text is extracted), too large or complex to read
    within upload_guard's limits, or has no text at all; upload_guard.TextTooLong once its text passes max_chars.

    pypdf runs in a separate memory-, CPU- and time-limited process (upload_guard.pdf_page_texts), never in this one.
    """
    pages = [strip_nul_bytes(page).translate(_LIGATURES)
             for page in pdf_page_texts(data, max_pages=max_pages, max_chars=max_chars)]
    if not any(page.strip() for page in pages):
        raise ValueError("This PDF has no selectable text. Upload the Word file or paste the text.")
    return pages


def pdf_text(data: bytes, *, max_pages: int = PDF_MAX_PAGES, max_chars: int = PDF_MAX_CHARS) -> str:
    """The PDF's text, pages joined with blank lines. Shared helper: the contract upload (Phase 13) and the setup
    autofill (Phase 14) both read uploaded PDFs through it. Raises ValueError with a plain message (see pdf_pages)."""
    return "\n\n".join(page.strip() for page in pdf_pages(data, max_pages=max_pages, max_chars=max_chars)).strip()


def _pdf_contract_markdown(data: bytes, *, max_chars: int) -> tuple[str, str]:
    return _pdf_markdown(pdf_pages(data, max_chars=max_chars))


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
        for position in range(start, len(items)):  # no slice: a copy of the rest per line made this quadratic
            item = items[position]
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
    """Wrapped lines as one paragraph: a hyphen at a line end runs into a lower-case continuation, else one space.
    Pieces are joined once at the end; growing one string per line made a paragraph of many lines quadratic."""
    out = [lines[0]]
    for line in lines[1:]:
        if not (out[-1].endswith("-") and line[:1].islower()):
            out.append(" ")
        out.append(line)
    return "".join(out)
