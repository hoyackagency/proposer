"""Security follow-up to Phase 13 plan 13-03, round 2, at the routes: request bodies are capped before they are spooled,
the transcript upload is bounded and decoded through the guard, client logos are checked from their header and
re-encoded at upload (and stored ones are checked before an export decodes them), and a saturated parse pool answers
503 at once. Every hostile file is built in memory."""

import io
import time
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import starlette.formparsers as formparsers
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image

from app.api.body_limit import MULTIPART_ALLOWANCE
from app.core.config import get_settings
from app.main import app
from app.models import Client, Proposal, Transcript
from app.services import image_guard, upload_guard
from tests.process_memory import API_PROCESS_GROWTH_MB, measure

MB = 1024 * 1024
API = "/api/v1"
UPLOAD_CAP = upload_guard.MAX_UPLOAD_BYTES + MULTIPART_ALLOWANCE
LOGO_CAP = image_guard.LOGO_MAX_BYTES + MULTIPART_ALLOWANCE
FIXTURE_PDF = Path(__file__).parent / "fixtures" / "contracts" / "nda-sample.pdf"


@pytest.fixture
def http():
    return TestClient(app)


@pytest.fixture
def spooled(monkeypatch) -> dict:
    """Bytes the multipart parser writes to its upload files (memory, then a temporary file on disk)."""
    count = {"bytes": 0}

    class Counting(formparsers.SpooledTemporaryFile):
        def write(self, data):
            count["bytes"] += len(data)
            return super().write(data)

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", Counting)
    return count


def multipart_chunks(field: str, filename: str, size: int, piece: int = 64 * 1024, boundary: str = "r2boundary"):
    """A multipart body carrying a `size`-byte file, as the `piece`-sized ASGI messages a server passes on."""
    yield (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
           "Content-Type: application/octet-stream\r\n\r\n").encode()
    zeros = b"\0" * piece
    for _ in range(size // piece):
        yield zeros
    yield f"\r\n--{boundary}--\r\n".encode()


def asgi_request(method: str, path: str, chunks, headers: list[tuple[bytes, bytes]]) -> tuple[int, dict, int]:
    """Send a body to the app message by message, as uvicorn does (Starlette's TestClient joins a streamed body into
    one message). The response status, its JSON body, and how many body bytes the app read."""
    import asyncio
    import json

    read = 0
    pieces = iter(chunks)
    sent: list[dict] = []

    async def receive():
        nonlocal read
        piece = next(pieces, None)
        if piece is None:
            return {"type": "http.request", "body": b"", "more_body": False}
        read += len(piece)
        return {"type": "http.request", "body": piece, "more_body": True}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": headers,
             "client": ("127.0.0.1", 50000), "server": ("testserver", 80)}
    asyncio.run(app(scope, receive, send))
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return sent[0]["status"], json.loads(body), read


UPLOAD_ROUTES = [
    pytest.param("POST", f"{API}/setup/autofill", "file", "setup.md", UPLOAD_CAP, "25 MB", id="setup"),
    pytest.param("POST", f"{API}/setup/autofill/batch", "files", "setup.md", UPLOAD_CAP, "25 MB in all", id="setup-batch"),
    pytest.param("POST", f"{API}/imports/contract", "file", "c.docx", UPLOAD_CAP, "25 MB", id="contract"),
    pytest.param("POST", f"{API}/imports/extract-text", "file", "c.docx", UPLOAD_CAP, "25 MB", id="extract-text"),
    pytest.param("POST", f"{API}/imports/scan-proposal", "file", "c.docx", UPLOAD_CAP, "25 MB", id="scan-proposal"),
    pytest.param("POST", f"{API}/proposals/{uuid4()}/sources/documents", "file", "brief.pdf", UPLOAD_CAP, "25 MB",
                 id="proposal-source-document"),
    pytest.param("POST", f"{API}/proposals/{uuid4()}/transcripts", "file", "t.txt", UPLOAD_CAP, "25 MB",
                 id="transcript"),
    pytest.param("POST", f"{API}/clients/{uuid4()}/logo", "logo", "l.png", LOGO_CAP, "2.5MB", id="client-logo"),
    pytest.param("PUT", f"{API}/settings/identity/logo", "logo", "l.png", LOGO_CAP, "2.5 MB", id="identity-logo"),
]


# -- Finding 3: a body over its route's cap is never spooled -----------------------------------------------------------


@pytest.mark.parametrize(("method", "url", "field", "filename", "cap", "words"), UPLOAD_ROUTES)
def test_a_declared_body_over_the_cap_is_refused_before_a_byte_is_spooled(http, spooled, method, url, field, filename,
                                                                         cap, words) -> None:
    body = b"\0" * (cap + MB)
    res = http.request(method, url, files={field: (filename, body, "application/octet-stream")})
    assert res.status_code == 413 and words in res.json()["detail"]
    assert spooled["bytes"] == 0


@pytest.mark.parametrize(("method", "url", "field", "filename", "cap", "words"), UPLOAD_ROUTES)
def test_a_chunked_body_is_refused_at_the_cap_not_after_it_is_spooled(spooled, method, url, field, filename, cap,
                                                                     words) -> None:
    """Round 1: Starlette's parser wrote all of a 400 MB body to disk before the route's own 413. A body without a
    Content-Length is now counted as it is read and refused at the cap."""
    headers = [(b"content-type", b"multipart/form-data; boundary=r2boundary"), (b"transfer-encoding", b"chunked")]
    status, body, read = asgi_request(method, url, multipart_chunks(field, filename, cap + 16 * MB), headers)
    assert status == 413 and words in body["detail"]
    assert read <= cap + 64 * 1024 and spooled["bytes"] <= cap  # stopped at the cap, 16 MB before the end
    if url.endswith("identity/logo"):
        assert body["code"] == "logo_too_large"  # the shape of that route's own refusals


def test_a_file_at_the_route_limit_still_gets_the_route_s_answer(http) -> None:
    res = http.post(f"{API}/imports/contract", files={"file": ("big.txt", b"a" * (25 * MB + 1), "text/plain")})
    assert res.status_code == 413 and res.json()["detail"] == "The file is larger than 25 MB. Upload a smaller file."


def test_other_routes_are_not_limited(http) -> None:
    res = http.post(f"{API}/clients", json={"company_name": "x" * (3 * MB)})  # over the logo cap, not an upload route
    assert res.status_code != 413


# -- Finding 4: the transcript upload --------------------------------------------------------------------------------


@pytest.fixture
def proposal_id(db_session):
    client = Client(company_name="Acme")
    db_session.add(client)
    db_session.flush()
    proposal = Proposal(client_id=client.id, title="Site")
    db_session.add(proposal)
    db_session.commit()
    return proposal.id


def test_a_transcript_that_is_not_utf8_is_a_plain_422(http, proposal_id) -> None:
    """Round 1: (await file.read()).decode("utf-8") raised UnicodeDecodeError, a 500."""
    url = f"{API}/proposals/{proposal_id}/transcripts"
    res = http.post(url, files={"file": ("call.txt", b"Q: budget?\n\x93A: about $40k\x94", "text/plain")})
    assert res.status_code == 422 and res.json()["detail"] == upload_guard.TEXT_NOT_UTF8


def test_a_transcript_is_bounded_and_read_through_the_guard(http, proposal_id, db_session) -> None:
    url = f"{API}/proposals/{proposal_id}/transcripts"
    res = http.post(url, files={"file": ("call.txt", "﻿Q: Budget?\nA: $40k\x00".encode(), "text/plain")})
    assert res.status_code == 200
    assert db_session.get(Transcript, UUID(res.json()["id"])).content == "Q: Budget?\nA: $40k"
    res = http.post(url, files={"file": ("call.txt", b"a" * (25 * MB + 1), "text/plain")})
    assert res.status_code == 413 and "25 MB" in res.json()["detail"]
    document = Document()
    document.add_paragraph("Q: What is the timeline?")
    out = io.BytesIO()
    document.save(out)
    res = http.post(url, files={"file": ("call.docx", out.getvalue(), "application/octet-stream")})
    assert res.status_code == 200
    assert db_session.get(Transcript, UUID(res.json()["id"])).content == "Q: What is the timeline?"
    res = http.post(url, files={"file": ("call.docx", b"PK\x03\x04 not a zip", "application/octet-stream")})
    assert res.status_code == 422 and res.json()["detail"] == upload_guard.WORD_UNREADABLE
    assert http.post(url, data={"content": "Pasted notes"}).status_code == 200


# -- Finding 5: client logos -----------------------------------------------------------------------------------------


def webp_header_only(width: int, height: int) -> bytes:
    """A lossless WEBP of width x height pixels in which every pixel costs no bits (each prefix code has one symbol):
    the whole file is its header, about 30 bytes, and decoding it allocates width x height x 4 bytes."""
    fields = [(width - 1, 14), (height - 1, 14), (0, 1), (0, 3), (0, 1), (0, 1), (0, 1)] + [(1, 1), (0, 1), (0, 1),
                                                                                          (0, 1)] * 5
    bits = count = 0
    for value, size in fields:
        bits |= value << count
        count += size
    chunk = b"\x2f" + bits.to_bytes((count + 7) // 8, "little")
    body = b"WEBP" + b"VP8L" + len(chunk).to_bytes(4, "little") + chunk + b"\0" * (len(chunk) % 2)
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def image_bytes(size: tuple[int, int], fmt: str, mode: str = "RGB", color="navy") -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, format=fmt)
    return out.getvalue()


@pytest.fixture
def client_id(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "client_assets_dir", str(tmp_path / "assets"))
    client = Client(company_name="Logo Co")
    db_session.add(client)
    db_session.commit()
    return client.id


def test_the_header_only_webp_is_what_it_claims() -> None:
    small = Image.open(io.BytesIO(webp_header_only(64, 32)))
    small.load()
    assert (small.format, small.size) == ("WEBP", (64, 32))
    assert len(webp_header_only(16_383, 10_900)) < 40


def test_a_logo_bomb_is_refused_from_its_header(http, client_id, tmp_path) -> None:
    """The verifier's 38-byte WEBP of 16,383 x 10,900 pixels: round 1 stored it, and a DOCX export then took 2.7 GB."""
    bomb = webp_header_only(16_383, 10_900)
    res = http.post(f"{API}/clients/{client_id}/logo", files={"logo": ("logo.webp", bomb, "image/webp")})
    assert res.status_code == 400 and res.json()["detail"] == image_guard.LOGO_TOO_MANY_PIXELS
    assert not (tmp_path / "assets").exists() or not list((tmp_path / "assets").iterdir())
    bomb = webp_header_only(5_000, 5_000)  # under PIL's own limits, over the logo limit
    res = http.post(f"{API}/clients/{client_id}/logo", files={"logo": ("logo.webp", bomb, "image/webp")})
    assert res.status_code == 400 and res.json()["detail"] == image_guard.LOGO_TOO_MANY_PIXELS
    result = measure(tmp_path, bomb, "image_guard.logo_png(data)", "from app.services import image_guard")
    assert "ImageRejected" in result["outcome"] and result["growth_mb"] < 10 and result["seconds"] < 1, result


def test_a_file_that_is_not_an_image_is_refused(http, client_id) -> None:
    for name, data in (("l.png", b"\x89PNG\r\n\x1a\n not really"), ("l.jpg", b"GIF89a"), ("l.webp", b"RIFF....WEBP")):
        res = http.post(f"{API}/clients/{client_id}/logo", files={"logo": (name, data, "image/png")})
        assert res.status_code == 400 and res.json()["detail"] == image_guard.LOGO_NOT_IMAGE
    gif = image_bytes((10, 10), "GIF", "P", 1)  # a real image of a type a logo may not be
    res = http.post(f"{API}/clients/{client_id}/logo", files={"logo": ("l.png", gif, "image/png")})
    assert res.status_code == 400 and res.json()["detail"] == image_guard.LOGO_NOT_IMAGE


@pytest.mark.parametrize(("name", "data", "size", "mode"), [
    pytest.param("l.png", image_bytes((600, 200), "PNG", "RGBA", (0, 0, 128, 128)), (600, 200), "RGBA", id="png"),
    pytest.param("l.jpg", image_bytes((3000, 1500), "JPEG"), (2048, 1024), "RGB", id="large-jpeg-scaled"),
    pytest.param("l.webp", image_bytes((300, 300), "WEBP", "RGBA", (200, 0, 0, 0)), (300, 300), "RGBA", id="webp"),
])
def test_an_ordinary_logo_is_stored_as_a_capped_png(http, client_id, tmp_path, name, data, size, mode) -> None:
    res = http.post(f"{API}/clients/{client_id}/logo", files={"logo": (name, data, "image/png")})
    assert res.status_code == 200
    stored = tmp_path / "assets" / f"{client_id}.png"
    assert res.json()["logo_path"] == str(stored)
    with Image.open(stored) as image:
        assert (image.format, image.size, image.mode) == ("PNG", size, mode)
    assert stored.stat().st_size < image_guard.LOGO_MAX_BYTES


def test_a_stored_logo_bomb_is_not_decoded_for_a_docx_export(tmp_path) -> None:
    """Logos stored before this change were never decoded at upload; _docx_safe_image converts a WEBP for Word. 100
    million pixels is under PIL's default error threshold, so round 1 decoded it: +1.5 GB from 28 bytes."""
    stored = tmp_path / "old-logo.webp"
    stored.write_bytes(webp_header_only(10_000, 10_000))
    result = measure(tmp_path, b"", f"assert document_service._docx_safe_image(Path({str(stored)!r})) is None",
                     "from app.services import document_service")
    assert result["outcome"] == "accepted" and result["growth_mb"] < API_PROCESS_GROWTH_MB, result
    ordinary = tmp_path / "ok-logo.webp"
    ordinary.write_bytes(image_bytes((120, 60), "WEBP"))
    from app.services import document_service

    converted = document_service._docx_safe_image(ordinary)
    assert converted is not None and Image.open(converted).size == (120, 60)


# -- Finding 6: a saturated parse pool answers 503 at once -----------------------------------------------------------


def test_parses_beyond_the_pool_get_503_with_retry_after(http) -> None:
    document = Document()
    document.add_paragraph("Clause.")
    out = io.BytesIO()
    document.save(out)
    word, pdf = out.getvalue(), FIXTURE_PDF.read_bytes()
    held = 0
    try:
        while upload_guard._PARSE_SLOTS.acquire(blocking=False):
            held += 1
        assert held == upload_guard.PARSE_MAX_CONCURRENT
        for url, name, data in ((f"{API}/imports/contract", "c.docx", word), (f"{API}/imports/extract-text", "b.pdf", pdf),
                                (f"{API}/imports/scan-proposal", "c.docx", word)):
            started = time.monotonic()
            res = http.post(url, files={"file": (name, data, "application/octet-stream")})
            assert res.status_code == 503 and res.json()["detail"] == upload_guard.PARSER_BUSY
            assert res.headers["Retry-After"] == str(upload_guard.PARSE_RETRY_AFTER_SECONDS)
            assert time.monotonic() - started < upload_guard.PARSE_SLOT_WAIT_SECONDS + 2
    finally:
        for _ in range(held):
            upload_guard._PARSE_SLOTS.release()
    assert http.post(f"{API}/imports/contract", files={"file": ("c.docx", word, "application/octet-stream")}).json()[
        "body_markdown"] == "Clause."


def test_a_slot_freed_while_waiting_is_taken(http, monkeypatch) -> None:
    import threading

    held = [upload_guard._PARSE_SLOTS.acquire(blocking=False) for _ in range(upload_guard.PARSE_MAX_CONCURRENT)]
    assert all(held)
    monkeypatch.setattr(upload_guard, "PARSE_SLOT_WAIT_SECONDS", 5.0)
    threading.Timer(0.5, upload_guard._PARSE_SLOTS.release).start()  # one parse finishes half a second in
    try:
        assert "Mutual Non-Disclosure Agreement" in upload_guard.pdf_page_texts(FIXTURE_PDF.read_bytes(),
                                                                                 max_chars=100_000)[0]
    finally:
        for _ in range(len(held) - 1):
            upload_guard._PARSE_SLOTS.release()


@pytest.mark.parametrize("route,slot", [("/imports/contract", "UPLOAD_SLOTS"),
                                        (f"/proposals/{uuid4()}/recordings", "RECORDING_SLOTS")])
def test_spool_admission_before_body_read(monkeypatch, route, slot):
    import threading

    from app.api import body_limit

    gate = threading.BoundedSemaphore(1)
    monkeypatch.setattr(body_limit, slot, gate)
    with gate:
        status, _, read = asgi_request("POST", API + route, [b"data"], [])
        assert status == 503 and read == 0


def test_aborted_request_releases_admission(monkeypatch):
    import asyncio
    import threading

    from app.api import body_limit

    async def abort(scope, receive, send):
        raise asyncio.CancelledError

    gate = threading.BoundedSemaphore(1)
    monkeypatch.setattr(body_limit, "UPLOAD_SLOTS", gate)
    app_limit = body_limit.UploadBodyLimit(abort, API)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app_limit({"type": "http", "path": API + "/imports/contract", "method": "POST"}, None, None))
    assert gate.acquire(blocking=False)


def test_worker_start_failure_reaps_child(monkeypatch):
    import threading

    children = []
    start = upload_guard.subprocess.Popen

    def track(*args, **kw):
        children.append(start(*args, **kw))
        return children[-1]

    def fail(*args):
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(upload_guard.subprocess, "Popen", track)
    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(upload_guard.UploadRejected):
        upload_guard.read_word(b"x", mode="docx_text", max_chars=20)
    assert children[0].poll() is not None and children[0].stdin.closed and children[0].stdout.closed


def test_only_workers_open_logo_bytes(monkeypatch, tmp_path):
    data = image_bytes((96, 48), "WEBP")
    path = tmp_path / "legacy.png"
    path.write_bytes(data)
    monkeypatch.setattr(Image, "open", lambda *_a, **_kw: pytest.fail("decoded in API"))
    assert image_guard.logo_png(data).startswith(b"\x89PNG")
    assert image_guard.export_logo(path).read_bytes().startswith(b"\x89PNG")
    path.write_bytes(b"\x89PNG\r\n\x1a\n invalid")
    assert image_guard.export_logo(path) is None


def test_overflowing_transcript_is_refused_without_saving(http, proposal_id, db_session, monkeypatch):
    from sqlmodel import select

    from app.api.routes import transcripts

    url = f"{API}/proposals/{proposal_id}/transcripts"
    monkeypatch.setattr(transcripts, "TRANSCRIPT_MAX_CHARS", 10)
    assert http.post(url, files={"file": ("notes.pdf", FIXTURE_PDF.read_bytes())}).status_code == 422
    assert http.post(url, data={"content": "a" * 11}).status_code == 422
    assert not db_session.exec(select(Transcript)).all()
    assert http.post(url, data={"content": "a" * 10}).status_code == 200


def test_scan_budgets(monkeypatch):
    from app.services import import_scan_service as scan

    monkeypatch.setattr(scan, "MAX_HEADINGS", 1)
    with pytest.raises(ValueError, match="headings"):
        scan.scan_proposal_text("# Summary\nTest\n# Scope\nTest")
    monkeypatch.setattr(scan, "MAX_FIGURES", 1)
    with pytest.raises(ValueError, match="figures"):
        scan.scan_proposal_text("# Summary\n$1 and $2")


def test_analysis_only_uses_latest_and_limits_excerpts(http, proposal_id):
    url = f"{API}/proposals/{proposal_id}/transcripts"
    assert http.post(url, data={"content": "Budget from earlier meeting"}).status_code == 200
    assert http.post(url, data={"content": ("a" * 3000 + " Budget\n") * 10}).status_code == 200
    result = http.post(url + "/analyze")
    assert result.status_code == 200 and result.json()
    for record in result.json():
        assert "earlier" not in record["answer"] and "Budget" in record["answer"]
        assert len(record["answer"]) <= 6002


def test_an_analysis_says_only_what_the_transcript_says(http, proposal_id):
    """Notes that named two products once gave eleven answers written for one other client."""
    url = f"{API}/proposals/{proposal_id}/transcripts"
    line = "Kelly keeps the pencil copies in a spreadsheet and types them into QuickBooks."
    assert http.post(url, data={"content": line}).status_code == 200
    records = http.post(url + "/analyze").json()
    assert records and {record["answer"] for record in records} == {line}


def test_body_never_resolves_logo_paths_or_renders_raw_paragraphs(monkeypatch, tmp_path):
    from app.services import document_service as docs

    monkeypatch.setattr(docs, "_asset_uri", lambda *args: pytest.fail("read an asset from body text"))
    marker = '<p align="center"><img src="example.png" alt="Client Logo" width="260" /></p>'
    prose = '<p class="cover-contact"><strong>ordinary prose</strong></p>'
    rendered = docs._parse_markdown(f"{marker}\n# Cover\n# Agreement\n{marker}\n{prose}", tmp_path,
                                    client_logo_uri="data:image/png;base64,AAAA")
    assert rendered.count('src="data:image/png;base64,AAAA"') == 1
    assert 'src="example.png"' not in rendered
    assert prose not in rendered and "&lt;strong&gt;" in rendered


def test_remote_transcript_reads_only_bounded_responses(monkeypatch):
    import httpx

    from app.services import fireflies_service as service

    monkeypatch.setattr(service, "_api_key", lambda: "fixture")

    def stream(*args, **kwargs):
        return httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, stream=httpx.ByteStream(b" " * (4 * MB + 1))))).stream(*args, **kwargs)

    monkeypatch.setattr(service.httpx, "stream", stream)
    with pytest.raises(service.FirefliesError, match="size or time"):
        service._post("", {})


def test_repeated_markers_embed_one_asset_and_links_use_known_schemes(tmp_path):
    from types import SimpleNamespace

    from app.services import document_service as docs

    chart = SimpleNamespace(svg="<svg></svg>", caption="Example")
    rendered = docs._parse_markdown("# Proposal\n# Pricing\n" + "<!-- chart:summary -->\n" * 4,
                                    tmp_path, charts={"images": {"summary": chart}})
    assert rendered.count("<svg></svg>") == 1
    assert "href=" not in docs._inline_markdown("[local](file:///example)", tmp_path)
    assert 'href="https://example.org"' in docs._inline_markdown("[site](https://example.org)", tmp_path)
