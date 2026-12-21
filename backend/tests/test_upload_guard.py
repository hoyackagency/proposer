"""Security follow-up to Phase 13 plan 13-03: a small upload cannot inflate to gigabytes, or minutes of work, while it
is turned into text. Every hostile file here is built in memory; none is committed."""

import copy
import os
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
    monkeypatch.setattr(import_service, "CONTRACT_READ_MAX_CHARS", 1_000)
    data = paragraphs_docx(500, "x" * 100)
    with pytest.raises(ContractTooLong, match="300,000-character limit"):
        contract_markdown("long.docx", data)
    assert len(calls) <= 10  # stopped at the limit, not after reading all 500 paragraphs
    with pytest.raises(TextTooLong):
        import_service._docx_text(data, max_chars=1_000)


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


def test_a_pdf_reader_that_dies_or_overruns_is_a_plain_refusal(monkeypatch) -> None:
    monkeypatch.setattr(upload_guard, "PDF_WORKER_MEMORY_BYTES", 16 * MB)  # too little to start: the child dies
    with pytest.raises(UploadRejected, match="too large or too complex"):
        pdf_text(FIXTURE_PDF.read_bytes())
    with pytest.raises(UploadRejected, match="too large or too complex"):
        extract_import_text("brief.pdf", FIXTURE_PDF.read_bytes())
    monkeypatch.setattr(upload_guard, "PDF_WORKER_MEMORY_BYTES", 1024 * MB)
    monkeypatch.setattr(upload_guard, "PDF_WORKER_TIMEOUT_SECONDS", 0.001)
    with pytest.raises(UploadRejected, match="too large or too complex"):
        pdf_text(FIXTURE_PDF.read_bytes())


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
