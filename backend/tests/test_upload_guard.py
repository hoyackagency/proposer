"""Security follow-up to Phase 13 plan 13-03 (rounds 1 and 2): a small upload cannot inflate to gigabytes, or minutes of
work, while it is turned into text, and nothing a parser does can grow the API process. Every hostile file here is
built in memory; none is committed. Tests that measure the API process run the call in a fresh Python process
(measure) and compare its peak resident memory before and after the call."""

import base64
import copy
import json
import os
import subprocess
import sys
import time
import zipfile
import zlib
from io import BytesIO
from pathlib import Path

import pypdf
import pytest
from docx import Document
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import EncodedStreamObject, NameObject, NumberObject

from app.main import app
from app.services import import_service, upload_guard
from app.services.import_service import ContractTooLong, contract_markdown, extract_import_text, pdf_text
from app.services.upload_guard import TextTooLong, UploadRejected, check_docx, docx_table_rows
from tests.process_memory import API_PROCESS_GROWTH_MB, measure

CONTRACT = "/api/v1/imports/contract"
EXTRACT = "/api/v1/imports/extract-text"
SCAN = "/api/v1/imports/scan-proposal"
MB = 1024 * 1024
FIXTURE_PDF = Path(__file__).parent / "fixtures" / "contracts" / "nda-sample.pdf"


@pytest.fixture
def client():
    return TestClient(app)


def post(client, url: str, name: str, data: bytes):
    return client.post(url, files={"file": (name, data, "application/octet-stream")})


def zip_bytes(entries: list[tuple[str, int, bytes]], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    """A zip with each (name, size, chunk) entry written as `size` bytes of `chunk` repeated, streamed in 1 MB writes."""
    out = BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        for name, size, chunk in entries:
            with archive.open(name, "w") as handle:
                left = size
                while left > 0:
                    piece = chunk[: min(left, len(chunk))]
                    handle.write(piece)
                    left -= len(piece)
    return out.getvalue()


def docx_bytes(document) -> bytes:
    out = BytesIO()
    document.save(out)
    return out.getvalue()


def paragraphs_docx(count: int, text: str = "Clause text.") -> bytes:
    document = Document()
    for _ in range(count):
        document.add_paragraph(text)
    return docx_bytes(document)


SPACES = b" " * MB
WORD_BOMB_51MB = zip_bytes([("[Content_Types].xml", 200, b"<Types/>"), ("word/document.xml", 51 * MB, SPACES)])


# -- Word: the archive is checked before python-docx opens it --------------------------------------------------------


def test_word_bomb_is_refused_before_python_docx_opens_it(client, monkeypatch) -> None:
    assert len(WORD_BOMB_51MB) < 100_000  # 51 MB of document text in a ~50 KB upload

    def opened(*args, **kwargs):
        raise AssertionError("python-docx opened the bomb")

    monkeypatch.setattr(import_service, "Document", opened)
    monkeypatch.setattr(upload_guard.zipfile, "ZipFile", opened)  # no archive reads in the API
    res = post(client, CONTRACT, "bomb.docx", WORD_BOMB_51MB)
    assert res.status_code == 422 and "50 MB" in res.json()["detail"]
    for url in (EXTRACT, SCAN):
        res = post(client, url, "bomb.docx", WORD_BOMB_51MB)
        assert res.status_code == 400 and "50 MB" in res.json()["detail"]
    with pytest.raises(UploadRejected, match="50 MB"):
        extract_import_text("bomb.docx", WORD_BOMB_51MB)


@pytest.mark.parametrize(
    ("build", "message"),
    [
        pytest.param(lambda: WORD_BOMB_51MB, upload_guard.WORD_TOO_BIG, id="main-part-over-50MB"),
        pytest.param(lambda: zip_bytes([("word/document.xml", 26 * MB, SPACES), ("word/styles.xml", 26 * MB, SPACES)]),
                     upload_guard.WORD_TOO_BIG, id="all-parts-over-50MB"),
        pytest.param(lambda: zip_bytes([("word/document.xml", 5 * MB, SPACES)]), upload_guard.WORD_RATIO,
                     id="ratio-over-100"),
        pytest.param(lambda: zip_bytes([("word/document.xml", 5 * MB, SPACES),
                                        ("word/media/pad.bin", 200_000, os.urandom(200_000))]),
                     upload_guard.WORD_RATIO, id="ratio-hidden-by-padding"),
        pytest.param(lambda: zip_bytes([(f"word/part{i}.xml", 10, b"0123456789") for i in range(2_001)],
                                       zipfile.ZIP_STORED),
                     upload_guard.WORD_TOO_MANY_PARTS, id="over-2000-entries"),
        pytest.param(lambda: b"this is not a zip archive", upload_guard.WORD_UNREADABLE, id="not-a-zip"),
        pytest.param(lambda: b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(512), upload_guard.WORD_LEGACY,
                     id="old-doc-or-password"),
    ],
)
def test_word_archive_limits(build, message: str) -> None:
    with pytest.raises(UploadRejected) as raised:
        check_docx(build())
    assert str(raised.value) == message


def test_ordinary_word_files_pass_the_archive_check() -> None:
    plain = paragraphs_docx(50)
    check_docx(plain)
    out = BytesIO(plain)
    with zipfile.ZipFile(out, "a") as archive:  # a 3 MB photo-like (incompressible) image is ordinary
        archive.writestr("word/media/image1.jpeg", os.urandom(3 * MB))
    check_docx(out.getvalue())


# -- Word: the walk over the opened document is bounded --------------------------------------------------------------


def test_paragraph_row_and_cell_limits(monkeypatch) -> None:
    monkeypatch.setattr(upload_guard, "DOCX_MAX_BLOCKS", 5)
    for read in (lambda data: contract_markdown("c.docx", data), lambda data: extract_import_text("c.docx", data)):
        with pytest.raises(UploadRejected, match="more than 5 paragraphs and tables"):
            read(paragraphs_docx(6))
        read(paragraphs_docx(5))
    monkeypatch.setattr(upload_guard, "DOCX_MAX_BLOCKS", 50_000)

    document = Document()
    table = document.add_table(rows=4, cols=3)
    table.cell(0, 0).text = "x"
    data = docx_bytes(document)
    monkeypatch.setattr(upload_guard, "DOCX_MAX_TABLE_ROWS", 3)
    with pytest.raises(UploadRejected, match="more than 3 rows"):
        contract_markdown("t.docx", data)
    monkeypatch.setattr(upload_guard, "DOCX_MAX_TABLE_ROWS", 5_000)
    monkeypatch.setattr(upload_guard, "DOCX_MAX_CELLS", 11)
    with pytest.raises(UploadRejected, match="more than 11 cells"):
        extract_import_text("t.docx", data)


def huge_span_docx() -> bytes:
    document = Document()
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "x"
    table._tbl.tr_lst[0].tc_lst[0].get_or_add_tcPr().grid_span = 1_000_000_000
    return docx_bytes(document)


def vertical_merge_docx(rows: int, text: str = "top") -> bytes:
    """One column whose first cell is vertically merged down `rows` more rows (python-docx recurses once per row)."""
    document = Document()
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = text
    first = table._tbl.tr_lst[0]
    first.tc_lst[0].get_or_add_tcPr().vMerge_val = "restart"
    for _ in range(rows):
        row = copy.deepcopy(first)
        row.tc_lst[0].tcPr.vMerge_val = "continue"
        for paragraph in row.tc_lst[0].p_lst:
            for run in paragraph.r_lst:
                paragraph.remove(run)
        table._tbl.append(row)
    return docx_bytes(document)


def test_hostile_table_markup_is_refused_or_read_quickly(client) -> None:
    res = post(client, CONTRACT, "span.docx", huge_span_docx())  # python-docx would build a billion-cell row
    assert res.status_code == 422 and "columns" in res.json()["detail"]
    res = post(client, EXTRACT, "span.docx", huge_span_docx())
    assert res.status_code == 400 and "columns" in res.json()["detail"]

    started = time.monotonic()  # python-docx's row.cells takes about 30 s on 1,500 such rows, then RecursionError
    text = extract_import_text("merged.docx", vertical_merge_docx(2_000))
    assert text.split("\n\n") == ["top"] * 2_001
    res = post(client, CONTRACT, "merged.docx", vertical_merge_docx(2_000))
    assert res.status_code == 200 and res.json()["body_markdown"].count("| top |") == 2_001
    assert time.monotonic() - started < 10


def test_a_merged_cell_repeated_down_a_table_is_charged_every_time() -> None:
    data = vertical_merge_docx(4_000, text="x" * 10_000)  # 10,000 characters shown 4,001 times: 40 million
    assert len(data) < 200_000
    with pytest.raises(TextTooLong):
        extract_import_text("repeat.docx", data)
    with pytest.raises(ContractTooLong, match="300,000"):
        contract_markdown("repeat.docx", data)


def test_merged_cells_read_as_python_docx_reads_them() -> None:
    document = Document()
    table = document.add_table(rows=4, cols=4)
    for r in range(4):
        for c in range(4):
            table.cell(r, c).text = f"r{r}c{c}"
    table.cell(0, 0).merge(table.cell(0, 2))  # across
    table.cell(1, 1).merge(table.cell(3, 1))  # down
    table.cell(2, 2).merge(table.cell(3, 3))  # both
    table = Document(BytesIO(docx_bytes(document))).tables[0]
    assert docx_table_rows(table) == [[cell.text for cell in row.cells] for row in table.rows]


def test_style_names_match_python_docx() -> None:
    document = Document()
    document.add_paragraph("Agreement", style="Title")
    document.add_paragraph("Services", style="Heading 1")
    document.add_paragraph("Scope", style="Heading 2")
    document.add_paragraph("Body")
    document.add_paragraph("Point", style="List Bullet")
    document.add_paragraph("Step", style="List Number")
    document = Document(BytesIO(docx_bytes(document)))
    names = import_service._StyleNames(document)
    expected = [p.style.name.strip().lower() for p in document.paragraphs]
    assert [names.name(p) for p in document.paragraphs] == expected
    assert expected[:4] == ["title", "heading 1", "heading 2", "normal"]
    document.paragraphs[3]._p.style = 'Missing"Quote'  # python-docx's XPath lookup fails on this id
    assert names.name(document.paragraphs[3]) == "normal"


def test_text_limit_stops_the_word_walk_early(monkeypatch) -> None:
    calls = []
    runs_markdown = import_service._runs_markdown

    def counted(paragraph):
        calls.append(1)
        return runs_markdown(paragraph)

    monkeypatch.setattr(import_service, "_runs_markdown", counted)
    data = paragraphs_docx(500, "x" * 100)
    with pytest.raises(TextTooLong):  # the walk itself (it runs in the parse child), here in this process to count it
        import_service._docx_markdown(data, max_chars=1_000)
    assert len(calls) <= 10  # stopped at the limit, not after reading all 500 paragraphs
    with pytest.raises(TextTooLong):
        import_service._docx_text(data, max_chars=1_000)
    monkeypatch.setattr(import_service, "CONTRACT_READ_MAX_CHARS", 1_000)  # the limit the API process sends the child
    with pytest.raises(ContractTooLong, match="300,000-character limit"):
        contract_markdown("long.docx", data)
    with pytest.raises(TextTooLong):
        upload_guard.read_word(data, mode="docx_text", max_chars=1_000)


def test_many_runs_in_one_paragraph_are_joined_in_linear_time() -> None:
    document = Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("w" * 20)
    run = paragraph._p.r_lst[0]
    for _ in range(100_000):
        paragraph._p.append(copy.deepcopy(run))
    started = time.monotonic()
    line = import_service._runs_markdown(paragraph)
    assert len(line) == 20 * 100_001 and time.monotonic() - started < 5


# -- PDF: read in a limited child process ----------------------------------------------------------------------------


def pdf_with_content(pages: int, decoded_bytes: int) -> bytes:
    """`pages` pages, each with its own content stream that inflates to `decoded_bytes` spaces."""
    packed = zlib.compress(b" " * decoded_bytes, 9)
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=612, height=792)
        stream = EncodedStreamObject()
        stream._data = packed
        stream[NameObject("/Filter")] = NameObject("/FlateDecode")
        stream[NameObject("/Length")] = NumberObject(len(packed))
        page[NameObject("/Contents")] = writer._add_object(stream)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def test_pdf_stream_bomb_is_refused(client) -> None:
    bomb = pdf_with_content(1, 30_000_000)  # one 30 MB content stream in a ~30 KB file
    assert len(bomb) < 100_000
    res = post(client, CONTRACT, "bomb.pdf", bomb)
    assert res.status_code == 422 and res.json()["detail"] == upload_guard.PDF_TOO_COMPLEX
    with pytest.raises(UploadRejected, match="too large or too complex"):
        pdf_text(bomb)


def test_pdf_content_spread_over_many_pages_is_capped() -> None:
    bomb = pdf_with_content(16, 10_000_000)  # each stream under pypdf's per-stream limit, 160 MB together
    with pytest.raises(UploadRejected, match="too large or too complex"):
        pdf_text(bomb)


def test_pdf_brief_bombs_are_refused(client) -> None:
    """A PDF brief (extract_import_text: /imports/extract-text, /imports/scan-proposal, proposal sources) is cut at
    its page and character limits, but a file that inflates past the reader's limits is refused."""
    bomb = pdf_with_content(1, 30_000_000)
    with pytest.raises(UploadRejected, match="too large or too complex"):
        extract_import_text("brief.pdf", bomb)
    for url in (EXTRACT, SCAN):
        res = post(client, url, "brief.pdf", bomb)
        assert res.status_code == 400 and res.json()["detail"] == upload_guard.PDF_TOO_COMPLEX
    with pytest.raises(UploadRejected, match="too large or too complex"):
        extract_import_text("brief.pdf", pdf_with_content(16, 10_000_000))


def test_pdf_is_never_parsed_in_the_api_process(monkeypatch) -> None:
    def parsed(*args, **kwargs):
        raise AssertionError("pypdf ran in the API process")

    monkeypatch.setattr(pypdf, "PdfReader", parsed)
    assert "Mutual Non-Disclosure Agreement" in pdf_text(FIXTURE_PDF.read_bytes())
    assert "Mutual Non-Disclosure Agreement" in extract_import_text("brief.pdf", FIXTURE_PDF.read_bytes())


def test_a_reader_that_dies_or_overruns_is_a_plain_refusal(monkeypatch) -> None:
    word = paragraphs_docx(3)
    monkeypatch.setattr(upload_guard, "PARSE_WORKER_MEMORY_BYTES", 16 * MB)  # too little to start: the child dies
    with pytest.raises(UploadRejected, match="too large or too complex"):
        pdf_text(FIXTURE_PDF.read_bytes())
    with pytest.raises(UploadRejected, match="too large or too complex"):
        extract_import_text("brief.pdf", FIXTURE_PDF.read_bytes())
    for read in (lambda: extract_import_text("c.docx", word), lambda: contract_markdown("c.docx", word)):
        with pytest.raises(UploadRejected) as raised:
            read()
        assert str(raised.value) == upload_guard.WORD_TOO_COMPLEX
    monkeypatch.setattr(upload_guard, "PARSE_WORKER_MEMORY_BYTES", 1024 * MB)
    monkeypatch.setattr(upload_guard, "PARSE_WORKER_TIMEOUT_SECONDS", 0.001)
    with pytest.raises(UploadRejected, match="too large or too complex"):
        pdf_text(FIXTURE_PDF.read_bytes())
    with pytest.raises(UploadRejected, match="too large or too complex"):
        extract_import_text("c.docx", word)


def test_pdf_text_limit(client, monkeypatch) -> None:
    with pytest.raises(TextTooLong):
        pdf_text(FIXTURE_PDF.read_bytes(), max_chars=50)
    monkeypatch.setattr(import_service, "CONTRACT_READ_MAX_CHARS", 50)
    res = post(client, CONTRACT, "nda.pdf", FIXTURE_PDF.read_bytes())
    assert res.status_code == 422 and "300,000-character limit" in res.json()["detail"]


def test_pdf_markdown_of_many_short_lines_is_linear() -> None:
    started = time.monotonic()  # the next-line lookup copied the rest of the list per line, and joins regrew a string
    title, body = import_service._pdf_markdown(["Agreement\n" + "word\n" * 200_000])
    assert title == "Agreement" and body.count("word") == 200_000
    assert time.monotonic() - started < 5


# -- Upload size on every import route -------------------------------------------------------------------------------


def test_every_import_route_refuses_more_than_25_mb(client) -> None:
    big = b"a" * (25 * MB + 1)
    for url in (CONTRACT, EXTRACT, SCAN):
        res = post(client, url, "big.txt", big)
        assert res.status_code == 413 and "25 MB" in res.json()["detail"]


def test_pypdf_limits_are_lowered_on_pypdf_7_and_pypdf_6(monkeypatch) -> None:
    """pypdf 7 (what the image installs) takes its limits through overwrite_configuration and refuses to read a
    PdfReader once the pypdf 6 module constants are changed; pypdf 6 has only the constants."""
    from pypdf import filters

    from app.services import pdf_worker

    class Configuration:
        pass

    current = Configuration()
    for name in pdf_worker._PYPDF_LIMITS:
        setattr(current, name, 75_000_000)
    seen: dict = {}
    monkeypatch.setattr(pypdf, "get_configuration", lambda: current, raising=False)
    monkeypatch.setattr(pypdf, "overwrite_configuration", lambda **values: seen.update(values), raising=False)
    for name in pdf_worker._PYPDF_LEGACY_LIMITS:
        monkeypatch.setattr(filters, name, 75_000_000, raising=False)
    pdf_worker.tighten_pypdf_limits()
    assert seen == dict.fromkeys(pdf_worker._PYPDF_LIMITS, pdf_worker.STREAM_LIMIT)
    assert all(getattr(filters, name) == 75_000_000 for name in pdf_worker._PYPDF_LEGACY_LIMITS)  # untouched on 7

    monkeypatch.delattr(pypdf, "overwrite_configuration")
    pdf_worker.tighten_pypdf_limits()
    assert all(getattr(filters, name) == pdf_worker.STREAM_LIMIT for name in pdf_worker._PYPDF_LEGACY_LIMITS)


# == Round 2 ==========================================================================================================
# The verifier's findings on round 1: the PDF child's stderr flooded the API process; python-docx still ran in the API
# process on files whose bytes passed every check but whose elements did not; the concurrency of parses was unbounded.

# -- Finding 1: nothing the PDF reader writes can grow the API process -------------------------------------------------


def hand_pdf(objects: list[bytes]) -> bytes:
    """A PDF of the given object bodies (object 1 is the catalog), with a correct cross-reference table."""
    out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def flate_stream(data: bytes) -> bytes:
    packed = zlib.compress(data, 9)
    return f"<< /Filter /FlateDecode /Length {len(packed)} >>\nstream\n".encode() + packed + b"\nendstream"


def pdf_with_font_map(cmap: bytes, pages: int = 1) -> bytes:
    """`pages` pages of one line of text in a font whose ToUnicode map is `cmap` (shared by every page)."""
    hello = b"BT /F1 12 Tf 72 720 Td (Mutual Non-Disclosure Agreement) Tj ET"
    kids = " ".join(f"{5 + 2 * i} 0 R" for i in range(pages))
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode(),
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 4 0 R >>", flate_stream(cmap)]
    for i in range(pages):
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                       f"/Contents {6 + 2 * i} 0 R >>".encode())
        objects.append(flate_stream(hello))
    return hand_pdf(objects)


# pypdf logs one warning per malformed line of a font's ToUnicode map. pypdf 7 (the image) stops preparing a map after
# about 200,000 lines, so long lines of an unprintable byte (each warning echoes the line) make the flood there: 86 MB
# of stderr from this 67 KB file. pypdf 6 reads every line: 9.9 million short ones made 254 MB from 20 KB.
FONT_MAP_FLOODS = {
    "long-lines": pdf_with_font_map(b"beginbfchar\n" + (b"\x01" * 99 + b"\n") * 195_000 + b"endbfchar\n"),
    "many-lines": pdf_with_font_map(b"beginbfchar\n" + b"x\n" * 9_900_000 + b"endbfchar\n"),
}


@pytest.mark.parametrize("name", FONT_MAP_FLOODS)
def test_pdf_reader_warnings_never_reach_the_api_process(tmp_path, name: str) -> None:
    """Round 1 buffered the child's stderr in the API process (capture_output) and never switched pypdf's logging off:
    +4.3 GB from a 162 KB PDF on pypdf 7.4.0. Now the child logs nothing and its stderr goes to /dev/null."""
    bomb = FONT_MAP_FLOODS[name]
    assert len(bomb) < 100_000
    for call in ("import_service.contract_markdown('flood.pdf', data)", "import_service.extract_import_text('b.pdf', data)"):
        result = measure(tmp_path, bomb, call)
        assert result["outcome"] == "accepted" or upload_guard.PDF_TOO_COMPLEX in result["outcome"], result
        assert result["growth_mb"] < API_PROCESS_GROWTH_MB and result["seconds"] < 30, result


FAKE_WORKER = r"""
import json, sys
request = json.loads(sys.argv[1])
sys.stdin.buffer.read()
for _ in range(200):  # 200 MB of warnings
    sys.stderr.buffer.write(b"warning " * 131072)
if request["mode"] == "flood":  # an answer far past any the real worker writes
    for _ in range(256):
        sys.stdout.buffer.write(b"x" * 1048576)
else:
    sys.stdout.buffer.write(json.dumps({"pages": ["read"]}).encode())
"""


def test_the_child_s_output_is_capped_and_its_stderr_discarded(tmp_path) -> None:
    worker = tmp_path / "fake_worker.py"
    worker.write_text(FAKE_WORKER)
    setup = f"upload_guard.PARSE_WORKER = Path({str(worker)!r})"
    answer = "result = upload_guard.run_pdf_worker(data, mode='{mode}', max_pages=300, max_chars=1000)\nassert result == {{'pages': ['read']}}"
    result = measure(tmp_path, b"%PDF", answer.format(mode="pages"), setup)
    assert result["outcome"] == "accepted" and result["growth_mb"] < 30, result  # 200 MB of stderr, none of it here
    result = measure(tmp_path, b"%PDF", answer.format(mode="flood"), setup)
    assert upload_guard.PDF_TOO_COMPLEX in result["outcome"], result  # killed at 8 MB of a 256 MB answer
    assert result["growth_mb"] < 30 and result["seconds"] < 10, result


# -- Finding 2: Word files are read in the limited child, after their elements are counted ---------------------------

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
CONTENT_TYPES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                 '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                 '<Default Extension="xml" ContentType="application/xml"/>'
                 '<Override PartName="/word/document.xml" ContentType='
                 '"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
PACKAGE_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
                'officeDocument" Target="word/document.xml"/></Relationships>')


def raw_docx(body: list[bytes], *, padding: int = 0) -> bytes:
    """A minimal .docx whose body is the concatenated pieces, plus `padding` bytes of incompressible comment so that
    a highly repetitive body still compresses less than DOCX_MAX_RATIO to 1 (an honest archive)."""
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES)
        archive.writestr("_rels/.rels", PACKAGE_RELS)
        with archive.open("word/document.xml", "w") as part:
            part.write(f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {W}><w:body>'.encode())
            if padding:
                part.write(b"<!--" + base64.b64encode(os.urandom(padding))[:padding] + b"-->")
            for piece in body:
                part.write(piece)
            part.write(b"</w:body></w:document>")
    return out.getvalue()


def repeated(unit: bytes, total: int) -> list[bytes]:
    block = unit * (MB // len(unit))
    return [block] * (total // len(block))


# The verifier's d5 and d6: each a ~600 KB upload that passes every archive check (45 MB unpacked, ratio about 75).
EMPTY_PARAGRAPHS_45MB = raw_docx(repeated(b"<w:p/>", 45 * MB), padding=700 * 1024)
ONE_PARAGRAPH_OF_EMPTY_RUNS_45MB = raw_docx([b"<w:p>", *repeated(b"<w:r/>", 45 * MB), b"</w:p>"], padding=700 * 1024)


@pytest.mark.parametrize(("bomb", "message"), [
    pytest.param(EMPTY_PARAGRAPHS_45MB, upload_guard.WORD_TOO_MANY_ELEMENTS, id="7.5M-empty-paragraphs"),
    pytest.param(ONE_PARAGRAPH_OF_EMPTY_RUNS_45MB, upload_guard.WORD_TOO_MANY_RUNS, id="7.5M-empty-runs-one-paragraph"),
])
def test_word_element_bombs_never_reach_the_api_process(tmp_path, bomb: bytes, message: str) -> None:
    """Round 1 parsed these in the API process: +1.0 GB (d5) and 90-130 s with +1.8 GB (d6), each from ~600 KB."""
    assert len(bomb) < 1_000_000
    check_docx(bomb)  # the archive itself is honest: bytes are not the problem, elements are
    for call in ("import_service.contract_markdown('bomb.docx', data)", "import_service.extract_import_text('b.docx', data)"):
        result = measure(tmp_path, bomb, call)
        assert result["outcome"] == f"UploadRejected: {message}", result
        assert result["growth_mb"] < API_PROCESS_GROWTH_MB and result["seconds"] < 10, result


def test_python_docx_never_runs_in_the_api_process(monkeypatch) -> None:
    def parsed(*args, **kwargs):
        raise AssertionError("python-docx ran in the API process")

    import docx

    monkeypatch.setattr(docx, "Document", parsed)
    monkeypatch.setattr(import_service, "Document", parsed)
    monkeypatch.setattr(upload_guard, "scan_docx_parts", parsed)
    data = paragraphs_docx(3, "Ordinary clause.")
    assert extract_import_text("c.docx", data) == "Ordinary clause.\n\nOrdinary clause.\n\nOrdinary clause."
    assert contract_markdown("c.docx", data).body_markdown == "Ordinary clause.\n\nOrdinary clause.\n\nOrdinary clause."


def test_elements_are_counted_in_every_part_before_python_docx_parses_any(monkeypatch) -> None:
    monkeypatch.setattr(upload_guard, "DOCX_MAX_ELEMENTS", 30_000)  # python-docx's own template has about 18,600
    for read in (lambda data: contract_markdown("c.docx", data), lambda data: extract_import_text("c.docx", data)):
        with pytest.raises(UploadRejected) as raised:
            read(paragraphs_docx(5_000))  # 3 elements a paragraph
        assert str(raised.value) == upload_guard.WORD_TOO_MANY_ELEMENTS
        read(paragraphs_docx(1_000))
    styles_bomb = replace_part(paragraphs_docx(1), "word/styles.xml",  # a short document, a huge style part
                               f'<w:styles {W}>'.encode() + b"<w:style/>" * 25_000 + b"</w:styles>")
    with pytest.raises(UploadRejected) as raised:
        extract_import_text("c.docx", styles_bomb)
    assert str(raised.value) == upload_guard.WORD_TOO_MANY_ELEMENTS
    with pytest.raises(UploadRejected) as raised:
        upload_guard.scan_docx_parts(styles_bomb)  # the same check, as the child runs it
    assert str(raised.value) == upload_guard.WORD_TOO_MANY_ELEMENTS


def replace_part(data: bytes, name: str, content: bytes) -> bytes:
    out = BytesIO()
    with zipfile.ZipFile(BytesIO(data)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for entry in source.infolist():
            target.writestr(entry.filename, content if entry.filename == name else source.read(entry.filename))
    return out.getvalue()


def test_runs_per_paragraph_and_per_table_cell_are_capped(monkeypatch) -> None:
    monkeypatch.setattr(upload_guard, "DOCX_MAX_PARAGRAPH_RUNS", 50)
    document = Document()
    paragraph = document.add_paragraph()
    for _ in range(51):
        paragraph.add_run("x")
    in_paragraph = docx_bytes(document)
    document = Document()
    cell = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    for _ in range(51):
        cell.add_run("y")
    in_cell = docx_bytes(document)
    for data in (in_paragraph, in_cell):
        for read in (lambda: contract_markdown("c.docx", data), lambda: extract_import_text("c.docx", data)):
            with pytest.raises(UploadRejected, match="more than 50 separately formatted pieces of text"):
                read()
    monkeypatch.setattr(upload_guard, "DOCX_MAX_PARAGRAPH_RUNS", 51)
    assert extract_import_text("c.docx", in_paragraph) == "x" * 51
    assert contract_markdown("c.docx", in_cell).body_markdown == "| " + "y" * 51 + " |\n| --- |"


def test_runs_across_the_document_are_capped(monkeypatch) -> None:
    monkeypatch.setattr(upload_guard, "DOCX_MAX_RUNS", 100)
    document = Document()
    for _ in range(101):
        document.add_paragraph().add_run("z")
    with pytest.raises(UploadRejected) as raised:
        extract_import_text("c.docx", docx_bytes(document))
    assert str(raised.value) == upload_guard.WORD_TOO_MANY_RUNS


def test_style_and_list_indexes_are_capped(monkeypatch) -> None:
    document = Document()
    listed = document.add_paragraph("First item")
    num_pr = listed._p.get_or_add_pPr().get_or_add_numPr()
    num_pr.get_or_add_ilvl().val = 0
    num_pr.get_or_add_numId().val = 1
    data = docx_bytes(document)
    many_styles = replace_part(data, "word/styles.xml", f'<w:styles {W}>'.encode() + b"".join(
        f'<w:style w:type="paragraph" w:styleId="S{i}"><w:name w:val="s{i}"/></w:style>'.encode()
        for i in range(101)) + b"</w:styles>")
    many_lists = replace_part(data, "word/numbering.xml", f'<w:numbering {W}>'.encode() + b"".join(
        f'<w:num w:numId="{i}"><w:abstractNumId w:val="0"/></w:num>'.encode() for i in range(101)) + b"</w:numbering>")
    for bomb, limit in ((many_styles, "DOCX_MAX_STYLES"), (many_lists, "DOCX_MAX_LISTS")):
        with monkeypatch.context() as patch:
            patch.setattr(upload_guard, limit, 100)
            with pytest.raises(UploadRejected) as raised:
                contract_markdown("c.docx", bomb)
            assert str(raised.value) == upload_guard.WORD_TOO_MANY_STYLES
            patch.setattr(upload_guard, limit, 101)
            assert contract_markdown("c.docx", bomb).body_markdown == "- First item"


def test_a_large_ordinary_word_file_still_reads(monkeypatch) -> None:
    """Far below every limit: 3,000 paragraphs with headings, bold runs, a list and a table read as before."""
    document = Document()
    document.add_paragraph("Master Services Agreement", style="Title")
    for section in range(30):
        document.add_paragraph(f"Section {section}", style="Heading 1")
        document.add_paragraph("Covered item", style="List Bullet")
        for clause in range(100):
            paragraph = document.add_paragraph("The provider ")
            paragraph.add_run("shall").bold = True
            paragraph.add_run(f" deliver item {section}.{clause}.")
    table = document.add_table(rows=3, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Fee", "Amount"
    data = docx_bytes(document)
    started = time.monotonic()
    extract = contract_markdown("msa.docx", data)
    assert extract.title_suggestion == "Master Services Agreement"
    assert "## Section 29" in extract.body_markdown and "- Covered item" in extract.body_markdown
    assert "The provider **shall** deliver item 29.99." in extract.body_markdown
    assert "| Fee | Amount |" in extract.body_markdown
    assert "The provider shall deliver item 0.0." in extract_import_text("msa.docx", data)
    assert time.monotonic() - started < 30


def test_utf8_text_is_decoded_strictly() -> None:
    assert upload_guard.decode_utf8_text("﻿Q: Budget?\x00".encode()) == "Q: Budget?"
    with pytest.raises(UploadRejected) as raised:
        upload_guard.decode_utf8_text(b"\xff\xfe\x00not utf-8 \x93")
    assert str(raised.value) == upload_guard.TEXT_NOT_UTF8
