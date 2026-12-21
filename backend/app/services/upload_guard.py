"""Bounds on turning an uploaded document into text (security follow-up to Phase 13 plan 13-03).

Every path that reads an uploaded Word file or PDF goes through here: the contract upload (POST /imports/contract),
/imports/extract-text and /imports/scan-proposal (extract_import_text), proposal document sources including PDF briefs
(which call extract_import_text too) and the shared pdf_text helper Phase 14 reuses. A small upload must not be able
to inflate to gigabytes, or to minutes of work, inside python-docx or pypdf.

Word (.docx) is a zip archive. check_docx opens it with zipfile before python-docx sees it and refuses an archive that
would expand past DOCX_MAX_UNPACKED_BYTES (or whose main document part alone would), that is compressed more than
DOCX_MAX_RATIO to 1, or that has more than DOCX_MAX_ENTRIES entries. zipfile never returns more bytes for an entry than
its header declares (a longer stream fails the CRC check), so the declared sizes bound what python-docx can unpack.
The walk over the opened document is bounded too: iter_docx_blocks caps paragraphs and tables, docx_table_rows caps
rows and cells and reads merged cells without python-docx's per-cell recursion, and TextBudget stops the walk once the
text passes the caller's character limit instead of building all of it and measuring afterwards.

PDF text is read only in a separate process (run_pdf_worker, pdf_worker.py) with hard memory and CPU limits, a
wall-clock timeout and an empty environment; pypdf never runs in the API process on an upload. Inside the child
pypdf's per-stream decompression limits are lowered, decoded page content is capped across the document, and reading
stops at the page and character limits (refused for a contract, cut for a brief).

A file that trips any limit gets a plain-English refusal (UploadRejected, a ValueError, so every route's existing
ValueError handling answers with it); parser internals never reach the person uploading.
"""

from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path

from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

MAX_UPLOAD_BYTES = 25 * 1024 * 1024

DOCX_MAX_ENTRIES = 2_000
DOCX_MAX_UNPACKED_BYTES = 50 * 1024 * 1024
DOCX_MAIN_PART = "word/document.xml"
DOCX_MAX_MAIN_PART_BYTES = 50 * 1024 * 1024
DOCX_MAX_RATIO = 100
# Only archives and entries at least this large are held to DOCX_MAX_RATIO: a small part that compresses very well
# (a short run of repeated XML) cannot hurt, and refusing it would only refuse ordinary documents.
DOCX_RATIO_MIN_BYTES = 1024 * 1024
DOCX_MAX_BLOCKS = 50_000
DOCX_MAX_TABLE_ROWS = 5_000
DOCX_MAX_ROW_CELLS = 64  # Word itself stops at 63 columns
DOCX_MAX_CELLS = 200_000

PDF_MAX_PAGES = 300
PDF_WORKER = Path(__file__).with_name("pdf_worker.py")
PDF_WORKER_MEMORY_BYTES = 1024 * 1024 * 1024
PDF_WORKER_TIMEOUT_SECONDS = 120

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # legacy .doc, and Office files saved with a password
_P = qn("w:p")
_TBL = qn("w:tbl")

WORD_UNREADABLE = "The file could not be read as a Word document."
WORD_LEGACY = ("This is an older Word (.doc) file or a password-protected document, which cannot be read. "
               "Save it in Word as a .docx file without a password and upload that.")
WORD_TOO_MANY_PARTS = (f"This Word file has more than {DOCX_MAX_ENTRIES:,} internal parts, far more than a normal "
                       "document, so it was not opened. Save it again in Word and upload the new file.")
WORD_TOO_BIG = ("This Word file would expand to more than 50 MB when opened, so it was not opened. "
                "Remove large images or split the document, then upload it again.")
WORD_RATIO = (f"This Word file is compressed far more than a normal document (over {DOCX_MAX_RATIO} to 1), so it was "
              "not opened. Save it again in Word and upload the new file.")

PDF_UNREADABLE = "The file could not be read as a PDF."
PDF_ENCRYPTED = "This PDF is encrypted (password protected). Remove the password, or upload the Word file."
PDF_TOO_COMPLEX = ("This PDF is too large or too complex to read safely. "
                   "Upload the Word file, split the PDF, or paste the text.")
PDF_NOT_NOW = "The PDF could not be read right now. Try again, or upload the Word file."


class UploadRejected(ValueError):
    """An upload refused before or while it was read. The message is plain English for the person uploading."""


class TextTooLong(UploadRejected):
    """The document's text passed the caller's character limit; reading stopped there."""

    def __init__(self, limit: int, message: str | None = None):
        self.limit = limit
        super().__init__(message or f"The document's text is longer than {limit:,} characters. "
                                    "Split it into smaller files and upload them separately.")


class TextBudget:
    """A running character count over a document walk: TextTooLong as soon as the text read so far passes the limit."""

    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0

    def charge(self, characters: int) -> None:
        self.used += characters
        if self.used > self.limit:
            raise TextTooLong(self.limit)

    def add(self, text: str) -> str:
        self.charge(len(text))
        return text


# -- Word ------------------------------------------------------------------------------------------------------------


def check_docx(data: bytes) -> None:
    """Refuse a .docx whose zip archive could inflate past the limits. Call before python-docx opens the bytes."""
    if data[:8] == _OLE_MAGIC:
        raise UploadRejected(WORD_LEGACY)
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError, EOFError) as exc:
        raise UploadRejected(WORD_UNREADABLE) from exc
    if len(entries) > DOCX_MAX_ENTRIES:
        raise UploadRejected(WORD_TOO_MANY_PARTS)
    unpacked = sum(entry.file_size for entry in entries)
    packed = sum(entry.compress_size for entry in entries)
    main = sum(entry.file_size for entry in entries if entry.filename == DOCX_MAIN_PART)
    if unpacked > DOCX_MAX_UNPACKED_BYTES or main > DOCX_MAX_MAIN_PART_BYTES:
        raise UploadRejected(WORD_TOO_BIG)
    if unpacked >= DOCX_RATIO_MIN_BYTES and unpacked > DOCX_MAX_RATIO * max(packed, 1):
        raise UploadRejected(WORD_RATIO)
    for entry in entries:
        if entry.file_size >= DOCX_RATIO_MIN_BYTES and entry.file_size > DOCX_MAX_RATIO * max(entry.compress_size, 1):
            raise UploadRejected(WORD_RATIO)


def iter_docx_blocks(document) -> Iterator[Paragraph | Table]:
    """The body's paragraphs and tables in order, refusing a document with more than DOCX_MAX_BLOCKS of them."""
    count = 0
    for child in document.element.body.iterchildren():
        if child.tag not in (_P, _TBL):
            continue
        count += 1
        if count > DOCX_MAX_BLOCKS:
            raise UploadRejected(f"This Word document has more than {DOCX_MAX_BLOCKS:,} paragraphs and tables. "
                                 "Split it into smaller files and upload them separately.")
        yield Paragraph(child, document) if child.tag == _P else Table(child, document)


class CellCount:
    """Cells read across all of one document's tables, refused past DOCX_MAX_CELLS."""

    def __init__(self) -> None:
        self.used = 0

    def add(self, cells: int) -> None:
        self.used += cells
        if self.used > DOCX_MAX_CELLS:
            raise UploadRejected(f"The tables in this Word document have more than {DOCX_MAX_CELLS:,} cells. "
                                 "Split it into smaller files and upload them separately.")


def docx_table_rows(table: Table, *, budget: TextBudget | None = None,
                    cells: CellCount | None = None) -> list[list[str]]:
    """Each row's cell texts as python-docx's ``row.cells`` gives them (a cell spanning columns repeats, a vertically
    merged cell repeats the text of the cell above), within the row, column, cell and text limits.

    python-docx resolves each vertically merged cell by recursing up the rows (a few thousand merged rows take minutes
    and end in RecursionError) and repeats a spanning cell as many times as its gridSpan says, however large. Here each
    row keeps the texts of the row above, a span is checked against DOCX_MAX_ROW_CELLS before it is repeated, a merge
    with no cell above reads as empty, and every repeat is charged to the text budget.
    """
    rows: list[list[str]] = []
    above: dict[int, str] = {}
    for index, tr in enumerate(table._tbl.tr_lst):
        if index >= DOCX_MAX_TABLE_ROWS:
            raise UploadRejected(f"A table in this Word document has more than {DOCX_MAX_TABLE_ROWS:,} rows. "
                                 "Split the table or the document, then upload it again.")
        offset = tr.grid_before
        row: list[str] = []
        current: dict[int, str] = {}
        for tc in tr.tc_lst:
            span = max(tc.grid_span, 0)
            if len(row) + span > DOCX_MAX_ROW_CELLS:
                raise UploadRejected(f"A table row in this Word document has more than {DOCX_MAX_ROW_CELLS} "
                                     "columns, more than Word allows, so the file was not read.")
            text = above.get(offset, "") if tc.vMerge == "continue" else _Cell(tc, table).text
            if budget is not None:
                budget.charge(len(text) * span)
            row.extend([text] * span)
            for column in range(offset, offset + span):
                current[column] = text
            offset += span
        if cells is not None:
            cells.add(len(row))
        above = current
        rows.append(row)
    return rows


# -- PDF -------------------------------------------------------------------------------------------------------------


def run_pdf_worker(data: bytes, *, mode: str, max_pages: int, max_chars: int) -> dict:
    """The answer of pdf_worker.py (see its docstring for the modes and answers), run on data in a memory-, CPU- and
    time-limited child process with an empty environment.

    UploadRejected(PDF_TOO_COMPLEX) when the child answered too_large, timed out, or was stopped at a limit (or crashed)
    before it could answer; UploadRejected(PDF_NOT_NOW) when it could not be started.
    """
    command = [sys.executable, "-I", str(PDF_WORKER), mode, str(max_pages), str(max_chars),
               str(PDF_WORKER_MEMORY_BYTES)]
    try:  # an empty environment: the reader of an untrusted file never sees this process's settings or keys
        done = subprocess.run(command, input=data, capture_output=True, timeout=PDF_WORKER_TIMEOUT_SECONDS,
                              check=False, env={})
    except subprocess.TimeoutExpired as exc:
        raise UploadRejected(PDF_TOO_COMPLEX) from exc
    except OSError as exc:
        raise UploadRejected(PDF_NOT_NOW) from exc
    try:
        result = json.loads(done.stdout.decode("utf-8"))
    except ValueError as exc:  # stopped at the memory or CPU limit, or crashed, before it could answer
        raise UploadRejected(PDF_TOO_COMPLEX) from exc
    if not isinstance(result, dict):
        raise UploadRejected(PDF_TOO_COMPLEX)
    if result.get("error") == "too_large":
        raise UploadRejected(PDF_TOO_COMPLEX)
    return result


def pdf_page_texts(data: bytes, *, max_pages: int = PDF_MAX_PAGES, max_chars: int) -> list[str]:
    """The raw text layer of each page, read by run_pdf_worker (mode "pages").

    UploadRejected with a plain message when the PDF is unreadable, encrypted, longer than max_pages (checked before
    any text is extracted) or too large or complex to read within the limits; TextTooLong once its text passes
    max_chars.
    """
    result = run_pdf_worker(data, mode="pages", max_pages=max_pages, max_chars=max_chars)
    error = result.get("error")
    if error is None and isinstance(result.get("pages"), list):
        return [str(page) for page in result["pages"]]
    if error == "encrypted":
        raise UploadRejected(PDF_ENCRYPTED)
    if error == "pages":
        raise UploadRejected(f"This PDF has {result.get('pages', 'too many')} pages; the limit is {max_pages} pages.")
    if error == "too_long":
        raise TextTooLong(max_chars)
    raise UploadRejected(PDF_UNREADABLE)
