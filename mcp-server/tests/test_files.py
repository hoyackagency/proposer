"""Download links and the authenticated /files pass-through to the backend."""

import json

import httpx
import pytest
from starlette.testclient import TestClient

from proposer_mcp import files
from proposer_mcp.http_app import create_app
from tests.test_http_app import TOKEN
from tests.test_planning_tools import FakeClient, call
from proposer_mcp.server import build_server

P = "11111111-1111-1111-1111-111111111111"
D = "22222222-2222-2222-2222-222222222222"
PUBLIC = "https://lab.example.ts.net"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def tool_payload(mcp, name, args) -> dict:
    return json.loads(call(mcp, name, args)[0][0].text)


def streamed(status: int, body: bytes, headers: dict) -> httpx.Response:
    """A response whose body is still a stream, as a real transport returns it."""
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))


class Backend:
    def __init__(self, handler=None):
        self.requests: list[httpx.Request] = []
        self._handler = handler or (lambda r: streamed(
            200, b"%PDF-1.7 bytes",
            {"content-type": "application/pdf", "content-disposition": 'attachment; filename="x.pdf"',
                     "set-cookie": "a=b", "x-secret": "no"}))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)


@pytest.fixture
def backend(monkeypatch):
    b = Backend()
    monkeypatch.setattr(files, "backend_http",
                        lambda client: httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(b)))
    return b


def app_client() -> TestClient:
    return TestClient(create_app(FakeClient(), TOKEN), base_url="http://localhost")


def test_links_unchanged_without_public_url(monkeypatch) -> None:
    monkeypatch.delenv("PROPOSER_MCP_PUBLIC_URL", raising=False)
    fake = FakeClient()
    assert files.public_link(fake, f"/proposals/{P}/documents/{D}").startswith(fake.base_url)
    out = tool_payload(build_server(fake), "get_document_download_url", {"proposal_id": P, "document_id": D})
    assert out["url"] == f"{fake.base_url}/proposals/{P}/documents/{D}"


def test_links_use_public_url(monkeypatch) -> None:
    monkeypatch.setenv("PROPOSER_MCP_PUBLIC_URL", PUBLIC)
    fake = FakeClient()
    out = tool_payload(build_server(fake), "get_document_download_url", {"proposal_id": P, "document_id": D})
    assert out["url"] == f"{PUBLIC}/files/proposals/{P}/documents/{D}"
    out = tool_payload(build_server(fake), "download_planning_document",
                       {"proposal_id": P, "document_id": D, "format": "yaml"})
    assert out["url"] == f"{PUBLIC}/files/proposals/{P}/planning-documents/{D}/download?format=yaml"


def test_files_requires_token(backend) -> None:
    with app_client() as c:
        assert c.get(f"/files/proposals/{P}/documents/{D}").status_code == 401
    assert backend.requests == []


def test_backend_http_carries_the_machine_key_and_never_the_callers_token(monkeypatch) -> None:
    """With sign-in on (NRST-26) the backend refuses a download without a caller: the pass-through must send the
    server's own prop_ key, like every other backend call, and still never the MCP caller's bearer token."""
    from proposer_mcp.client import ProposerClient

    monkeypatch.delenv("PROPOSER_API_KEY", raising=False)
    keyed = files.backend_http(ProposerClient(base_url="http://test/api/v1", api_key="prop_machine"))
    assert keyed.headers["Authorization"] == "Bearer prop_machine"
    assert TOKEN not in str(keyed.headers)
    plain = files.backend_http(ProposerClient(base_url="http://test/api/v1"))
    assert "Authorization" not in plain.headers


def test_files_streams_document(backend) -> None:
    with app_client() as c:
        r = c.get(f"/files/proposals/{P}/documents/{D}", headers=AUTH)
    assert r.status_code == 200 and r.content == b"%PDF-1.7 bytes"
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == 'attachment; filename="x.pdf"'
    assert "set-cookie" not in r.headers and "x-secret" not in r.headers
    sent = backend.requests[0]
    assert str(sent.url) == f"http://test/api/v1/proposals/{P}/documents/{D}"
    assert "authorization" not in sent.headers and TOKEN not in str(sent.headers)


def test_files_planning_download_passes_format(backend) -> None:
    with app_client() as c:
        r = c.get(f"/files/proposals/{P}/planning-documents/{D}/download?format=csv&evil=1", headers=AUTH)
    assert r.status_code == 200
    assert str(backend.requests[0].url) == f"http://test/api/v1/proposals/{P}/planning-documents/{D}/download?format=csv"


@pytest.mark.parametrize("path", [
    "/files/proposals/x/documents/y",
    "/files/../health",
    f"/files/proposals/{P}/documents/{D}%2F..%2Fx",
    f"/files/proposals/{P}/documents/{D}/extra",
    f"/files/proposals/{P}/documents/{D}/",
    "/files/clients",
    "/files/",
    f"/files/proposals/{P}/planning-documents/{D}",
    f"/files/proposals/{P}/planning-documents/{D}/download?format=../x",
    f"/files/proposals/{P}/planning-documents/{D}/download?format=exe",
    f"/files/proposals/{P}/documents/{D}?x=1#frag",
])
def test_files_rejects_unmapped_paths(backend, path) -> None:
    if path.endswith("#frag"):
        path = path[:-5]  # a fragment never reaches the server; the mapped path with a stray query is fine
        with app_client() as c:
            assert c.get(path, headers=AUTH).status_code == 200
        assert "x=1" not in str(backend.requests[0].url)
        return
    with app_client() as c:
        r = c.get(path, headers=AUTH)
    assert r.status_code == 404
    assert backend.requests == []


def test_files_passes_backend_status(monkeypatch) -> None:
    b = Backend(lambda r: streamed(410, b'{"detail": "gone"}', {"content-type": "application/json"}))
    monkeypatch.setattr(files, "backend_http",
                        lambda client: httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(b)))
    with app_client() as c:
        r = c.get(f"/files/proposals/{P}/documents/{D}", headers=AUTH)
    assert r.status_code == 410


def test_files_backend_unreachable_is_502(monkeypatch) -> None:
    def boom(request):
        raise httpx.ConnectError("down")
    b = Backend(boom)
    monkeypatch.setattr(files, "backend_http",
                        lambda client: httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(b)))
    with app_client() as c:
        r = c.get(f"/files/proposals/{P}/documents/{D}", headers=AUTH)
    assert r.status_code == 502 and TOKEN not in r.text


def test_files_only_get(backend) -> None:
    with app_client() as c:
        assert c.post(f"/files/proposals/{P}/documents/{D}", headers=AUTH).status_code == 405


def test_files_closes_upstream_and_client_when_the_stream_fails(monkeypatch) -> None:
    closed = {"stream": False, "client": False}

    class Failing(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"first"
            raise httpx.ReadError("reset")

        async def aclose(self):
            closed["stream"] = True

    b = Backend(lambda r: httpx.Response(200, headers={"content-type": "application/pdf"}, stream=Failing()))

    def make(client):
        http = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(b))
        real = http.aclose

        async def aclose():
            closed["client"] = True
            await real()
        http.aclose = aclose
        return http

    monkeypatch.setattr(files, "backend_http", make)
    with app_client() as c:
        try:
            c.get(f"/files/proposals/{P}/documents/{D}", headers=AUTH)
        except Exception:  # noqa: BLE001 - the truncated stream surfaces as an error in the test client
            pass
    assert closed == {"stream": True, "client": True}
