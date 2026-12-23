"""Bounds on turning an uploaded document into text (security follow-up to Phase 13 plan 13-03, rounds 1 and 2).

Every path that reads an uploaded Word file or PDF goes through here: the contract upload (POST /imports/contract),
/imports/extract-text and /imports/scan-proposal (extract_import_text), proposal document sources including PDF briefs
(which call extract_import_text too) and the shared pdf_text helper Phase 14 reuses. A small upload must not be able
to inflate to gigabytes, or to minutes of work, inside the API process.

Neither python-docx nor pypdf ever runs on an upload in the API process. Both run in a separate process
(run_parse_worker, parse_worker.py) with an empty environment, hard address-space and CPU limits and a wall-clock
timeout. The child's stderr goes nowhere and its logging is off; its answer on stdout is read through a size cap and
the child is killed past it. At most PARSE_MAX_CONCURRENT children run at once in one API process; past that a request
is answered at once with ParserBusy (503, Retry-After) instead of waiting in an unbounded queue.

Word (.docx) is a zip archive. check_docx opens it with zipfile (inside the limited worker, where it reads
only the archive's directory) and refuses an archive that would expand past DOCX_MAX_UNPACKED_BYTES (or whose main
document part alone would), that is compressed more than DOCX_MAX_RATIO to 1, or that has more than DOCX_MAX_ENTRIES
entries. zipfile never returns more bytes for an entry than its header declares (a longer stream fails the CRC check),
so the declared sizes bound what python-docx can unpack. In the child, scan_docx_parts then counts the XML elements of
every part with a streaming parser that builds no tree, and refuses more than DOCX_MAX_ELEMENTS elements or
DOCX_MAX_RUNS runs before python-docx parses anything: bytes are not the cost of a Word file, elements are (45 MB of
empty paragraphs is a 600 KB upload that took a gigabyte to open). The walk over the opened document is bounded too:
iter_docx_blocks caps paragraphs and tables and the runs in each paragraph, docx_table_rows caps rows, cells and the
runs in each cell and reads merged cells without python-docx's per-cell recursion, the style and list indexes are
capped, and TextBudget stops the walk once the text passes the caller's character limit.

For PDFs, inside the child pypdf's per-stream decompression limits are lowered, decoded page content is capped across
the document, and reading stops at the page and character limits (refused for a contract, cut for a brief).

A file that trips any limit gets a plain-English refusal (UploadRejected, a ValueError, so every route's existing
ValueError handling answers with it); parser internals never reach the person uploading.
"""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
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
# XML elements across all parts of one Word file, counted before python-docx parses it. A long contract has tens of
# thousands; python-docx holds about 150 bytes per element, so this is a few hundred MB at most, inside the child.
DOCX_MAX_ELEMENTS = 1_500_000
# Runs (w:r) in the whole file, and in one paragraph or table cell: python-docx spends about 10 us on each run every
# time a paragraph's text is read, so a paragraph of millions of empty runs took minutes and read as no text at all.
DOCX_MAX_RUNS = 400_000
DOCX_MAX_PARAGRAPH_RUNS = 10_000
DOCX_MAX_STYLES = 20_000  # w:style entries in styles.xml (a document has a few hundred)
DOCX_MAX_LISTS = 20_000  # w:num and w:abstractNum entries in numbering.xml, each

PDF_MAX_PAGES = 300

# The child process that reads Word files and PDFs (parse_worker.py).
PARSE_WORKER = Path(__file__).with_name("parse_worker.py")
PARSE_WORKER_MEMORY_BYTES = 1024 * 1024 * 1024
PARSE_WORKER_TIMEOUT_SECONDS = 120
# The child's answer is JSON of at most max_chars characters of text (plus Markdown or page framing): at most 4 UTF-8
# bytes a character, 6 for a JSON-escaped control character. A longer answer is not one this code wrote; the child is
# killed and the file refused.
PARSE_OUTPUT_BYTES_PER_CHAR = 8
PARSE_OUTPUT_OVERHEAD_BYTES = 8 * 1024 * 1024
# Children running at once in one API process. Each may use PARSE_WORKER_MEMORY_BYTES and a CPU for up to
# PARSE_WORKER_TIMEOUT_SECONDS; a request that finds them all busy waits PARSE_SLOT_WAIT_SECONDS, then gets a 503.
PARSE_MAX_CONCURRENT = 4
PARSE_SLOT_WAIT_SECONDS = 1.0
PARSE_RETRY_AFTER_SECONDS = 10
_PARSE_SLOTS = threading.BoundedSemaphore(PARSE_MAX_CONCURRENT)
_READ_BY: ContextVar[float | None] = ContextVar("parse_read_by", default=None)

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # legacy .doc, and Office files saved with a password
_P = qn("w:p")
_R = qn("w:r")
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

WORD_TOO_COMPLEX = ("This Word file is too large or too complex to read safely. Split the document, or save it again "
                    "in Word, then upload it.")
WORD_TOO_MANY_ELEMENTS = ("This Word file holds far more markup than a normal document, so it was not opened. "
                          "Save it again in Word, or split the document, then upload it.")
WORD_TOO_MANY_RUNS = ("This Word file has far more separately formatted pieces of text than a normal document, so it "
                      "was not opened. Save it again in Word, or paste the text, then upload it.")
WORD_TOO_MANY_STYLES = ("This Word file has far more styles or list definitions than a normal document, so it was not "
                        "read. Save it again in Word and upload the new file.")
WORD_NOT_NOW = "The Word file could not be read right now. Try again, or paste the text."

PDF_UNREADABLE = "The file could not be read as a PDF."
PDF_ENCRYPTED = "This PDF is encrypted (password protected). Remove the password, or upload the Word file."
PDF_TOO_COMPLEX = ("This PDF is too large or too complex to read safely. "
                   "Upload the Word file, split the PDF, or paste the text.")
PDF_NOT_NOW = "The PDF could not be read right now. Try again, or upload the Word file."

PARSER_BUSY = "Too many documents are being read right now. Try again in a few seconds."
TEXT_NOT_UTF8 = "The file is not UTF-8 text. Save it as UTF-8 text (.txt) and upload it again."


@contextmanager
def read_by(deadline: float):
    """One time limit (time.monotonic()) for every document this thread reads inside the block, for a request that
    brings several. A child still running then is stopped and its file refused as too complex; a request that finds
    every child busy waits for a free one until then, instead of PARSE_SLOT_WAIT_SECONDS."""
    token = _READ_BY.set(deadline)
    try:
        yield
    finally:
        _READ_BY.reset(token)


class UploadRejected(ValueError):
    """An upload refused before or while it was read. The message is plain English for the person uploading."""


class ParserBusy(Exception):
    """Every document-reading child is busy (PARSE_MAX_CONCURRENT). Not a ValueError, so no route turns it into a
    refusal of the file: app.main answers it with 503 and Retry-After: PARSE_RETRY_AFTER_SECONDS."""

    def __init__(self) -> None:
        super().__init__(PARSER_BUSY)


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


class _ElementCounter:
    """lxml parser target: counts start tags and runs, builds nothing (no tree, no text)."""

    def __init__(self) -> None:
        self.elements = 0
        self.runs = 0

    def start(self, tag, attrib) -> None:  # two arguments: lxml then builds no namespace map per element
        self.elements += 1
        if tag == _R:
            self.runs += 1

    def close(self) -> None:
        return None


def scan_docx_parts(data: bytes, *, chunk_bytes: int = 1024 * 1024) -> None:
    """Refuse a .docx whose parts hold more than DOCX_MAX_ELEMENTS XML elements or DOCX_MAX_RUNS runs. Call after
    check_docx and before python-docx parses the file (it runs in the parse child, like python-docx).

    Every entry is streamed through lxml (the parser python-docx uses, so the same encodings and the same refusals) with
    a counting target that keeps no tree, in chunk_bytes pieces, and the counts are checked after each piece: memory
    stays flat and a part is abandoned a piece after it passes a limit. An entry that is not XML (an image) fails to
    parse at once and is skipped; python-docx does not parse it either, or fails on it the same way.
    """
    from lxml import etree

    counter = _ElementCounter()
    with zipfile.ZipFile(BytesIO(data)) as archive:
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            parser = etree.XMLParser(target=counter, resolve_entities=False, no_network=True, huge_tree=False,
                                     load_dtd=False)
            try:
                with archive.open(entry) as stream:
                    while chunk := stream.read(chunk_bytes):
                        parser.feed(chunk)
                        _check_counts(counter)
                    parser.close()
            except etree.XMLSyntaxError:
                pass  # not XML, or not well-formed: python-docx cannot parse it past this point either
            _check_counts(counter)


def _check_counts(counter: _ElementCounter) -> None:
    if counter.elements > DOCX_MAX_ELEMENTS:
        raise UploadRejected(WORD_TOO_MANY_ELEMENTS)
    if counter.runs > DOCX_MAX_RUNS:
        raise UploadRejected(WORD_TOO_MANY_RUNS)


def _check_runs(element) -> None:
    """Refuse a paragraph or table cell holding more than DOCX_MAX_PARAGRAPH_RUNS runs, before its text is read."""
    runs = 0
    for _ in element.iter(_R):
        runs += 1
        if runs > DOCX_MAX_PARAGRAPH_RUNS:
            raise UploadRejected(f"A paragraph in this Word document has more than {DOCX_MAX_PARAGRAPH_RUNS:,} "
                                 "separately formatted pieces of text. Save it again in Word, or paste the text.")


def iter_docx_blocks(document) -> Iterator[Paragraph | Table]:
    """The body's paragraphs and tables in order, refusing a document with more than DOCX_MAX_BLOCKS of them and a
    paragraph with more than DOCX_MAX_PARAGRAPH_RUNS runs."""
    count = 0
    for child in document.element.body.iterchildren():
        if child.tag not in (_P, _TBL):
            continue
        count += 1
        if count > DOCX_MAX_BLOCKS:
            raise UploadRejected(f"This Word document has more than {DOCX_MAX_BLOCKS:,} paragraphs and tables. "
                                 "Split it into smaller files and upload them separately.")
        if child.tag == _P:
            _check_runs(child)
            yield Paragraph(child, document)
        else:
            yield Table(child, document)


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
            if tc.vMerge == "continue":
                text = above.get(offset, "")
            else:
                _check_runs(tc)
                text = _Cell(tc, table).text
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


# -- The parse child -------------------------------------------------------------------------------------------------


class _WorkerFailed(Exception):
    """The child timed out, overran its output cap, or died before it answered."""


def _feed(pipe, data: bytes) -> None:
    try:
        pipe.write(data)
    except OSError:  # BrokenPipeError: the child died or was killed before it read everything
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def _read_capped(stream, limit: int, deadline: float) -> bytearray:
    """Everything the child writes to stdout until it closes it; _WorkerFailed past limit bytes or past deadline."""
    fd = stream.fileno()
    out = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _WorkerFailed("timeout")
            if not selector.select(remaining):
                continue
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                return out
            if len(out) + len(chunk) > limit:
                raise _WorkerFailed("output over the cap")
            out += chunk


def _run_child(data: bytes, request: dict, *, max_output: int) -> dict:
    """parse_worker.py's answer for request on data. _WorkerFailed when it timed out, wrote more than max_output bytes,
    or stopped (at its memory or CPU limit, or by crashing) without an answer; OSError when it could not start."""
    command = [sys.executable, "-I", str(PARSE_WORKER), json.dumps(request)]
    # An empty environment: the reader of an untrusted file never sees this process's settings or keys. No stderr
    # pipe: whatever the parsers print there is discarded by the kernel, never buffered here.
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env={}, close_fds=True)
    feeder = None
    try:
        feeder = threading.Thread(target=_feed, args=(child.stdin, data), daemon=True, name="parse-worker-stdin")
        feeder.start()
        deadline = time.monotonic() + PARSE_WORKER_TIMEOUT_SECONDS
        if request["mode"] in ("setup_html", "setup_css", "setup_logo"):
            # Count the DNS and HTTP time already spent against the whole website read.
            deadline = min(deadline, request["deadline"])
        if (limit := _READ_BY.get()) is not None:
            deadline = min(deadline, limit)
        output = _read_capped(child.stdout, max_output, deadline)
        child.wait(timeout=max(deadline - time.monotonic(), 0.1))
    except (_WorkerFailed, subprocess.TimeoutExpired, RuntimeError) as exc:
        raise _WorkerFailed(str(exc)) from exc
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        child.stdout.close()
        if feeder is not None and feeder.ident is not None:
            feeder.join(timeout=5)
        else:
            child.stdin.close()
    try:
        result = json.loads(output)
    except ValueError as exc:  # stopped at the memory or CPU limit, or crashed, before it could answer
        raise _WorkerFailed("no answer") from exc
    if not isinstance(result, dict):
        raise _WorkerFailed("no answer")
    return result


def run_parse_worker(data: bytes, request: dict, *, too_complex: str, not_now: str) -> dict:
    """The answer of parse_worker.py for request (mode, max_chars, ...) on data, run in a memory-, CPU-, time- and
    output-limited child process with an empty environment, at most PARSE_MAX_CONCURRENT at a time.

    ParserBusy when no child slot frees up within PARSE_SLOT_WAIT_SECONDS; UploadRejected(too_complex) when the child
    timed out, overran its output cap, or was stopped at a limit (or crashed) before it could answer;
    UploadRejected(not_now) when it could not be started.
    """
    max_chars = int(request["max_chars"])
    request = {**request, "max_memory": PARSE_WORKER_MEMORY_BYTES}
    max_output = min(24 * 1024 * 1024, PARSE_OUTPUT_BYTES_PER_CHAR * max_chars + PARSE_OUTPUT_OVERHEAD_BYTES)
    if request["mode"] in ("logo", "scan", "setup", "setup_logo"):
        max_output = 4 * 1024 * 1024
    limit = _READ_BY.get()
    wait = PARSE_SLOT_WAIT_SECONDS if limit is None else max(limit - time.monotonic(), 0)
    if not _PARSE_SLOTS.acquire(timeout=wait):
        raise ParserBusy()
    try:
        return _run_child(data, request, max_output=max_output)
    except _WorkerFailed as exc:
        raise UploadRejected(too_complex) from exc
    except OSError as exc:
        raise UploadRejected(not_now) from exc
    finally:
        _PARSE_SLOTS.release()


# -- Word, read in the child -----------------------------------------------------------------------------------------

WORD_LIMIT_NAMES = (
    "DOCX_MAX_ENTRIES", "DOCX_MAX_UNPACKED_BYTES", "DOCX_MAX_MAIN_PART_BYTES", "DOCX_MAX_RATIO",
    "DOCX_MAX_BLOCKS", "DOCX_MAX_TABLE_ROWS", "DOCX_MAX_ROW_CELLS", "DOCX_MAX_CELLS", "DOCX_MAX_ELEMENTS",
    "DOCX_MAX_RUNS", "DOCX_MAX_PARAGRAPH_RUNS", "DOCX_MAX_STYLES", "DOCX_MAX_LISTS",
)


def read_word(data: bytes, *, mode: str, max_chars: int) -> dict:
    """A .docx read in the parse child: mode "docx_text" gives {"text"}, "docx_markdown" gives {"title", "body"}.

    The child checks the archive directory before opening the document. It then counts the
    parts' elements (scan_docx_parts), opens the file with python-docx and walks it within this module's limits (sent
    with the request, so they are the API process's values). UploadRejected with a plain message past any limit or
    for an unreadable file, TextTooLong past max_chars, ParserBusy when every child is busy.
    """
    limits = {name: globals()[name] for name in WORD_LIMIT_NAMES}
    result = run_parse_worker(data, {"mode": mode, "max_pages": 0, "max_chars": max_chars, "limits": limits},
                              too_complex=WORD_TOO_COMPLEX, not_now=WORD_NOT_NOW)
    error = result.get("error")
    if error is None:
        if mode == "docx_text" and isinstance(result.get("text"), str):
            return result
        if mode == "docx_markdown" and isinstance(result.get("title"), str) and isinstance(result.get("body"), str):
            return result
        raise UploadRejected(WORD_UNREADABLE)
    if error == "too_long":
        raise TextTooLong(max_chars)
    if error == "too_large":
        raise UploadRejected(WORD_TOO_COMPLEX)
    message = result.get("message")
    if error == "rejected" and isinstance(message, str) and 0 < len(message) <= 1_000:
        raise UploadRejected(message)
    raise UploadRejected(WORD_UNREADABLE)


# -- PDF, read in the child ------------------------------------------------------------------------------------------


def run_pdf_worker(data: bytes, *, mode: str, max_pages: int, max_chars: int) -> dict:
    """The answer of pdf_worker.read (see its docstring for the modes and answers), run in the parse child.

    UploadRejected(PDF_TOO_COMPLEX) when the child answered too_large, timed out, overran its output cap, or was
    stopped at a limit (or crashed) before it could answer; UploadRejected(PDF_NOT_NOW) when it could not be started;
    ParserBusy when every child is busy.
    """
    result = run_parse_worker(data, {"mode": mode, "max_pages": max_pages, "max_chars": max_chars},
                              too_complex=PDF_TOO_COMPLEX, not_now=PDF_NOT_NOW)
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


# -- Plain text ------------------------------------------------------------------------------------------------------


def decode_utf8_text(data: bytes) -> str:
    """Uploaded bytes as UTF-8 text (a byte-order mark dropped, NUL characters removed, which Postgres cannot store);
    UploadRejected(TEXT_NOT_UTF8) when they are not UTF-8."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise UploadRejected(TEXT_NOT_UTF8) from exc
    return text.replace("\x00", "")
