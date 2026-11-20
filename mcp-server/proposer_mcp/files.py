"""Download links for remote clients, and the authenticated ``/files`` pass-through to the backend.

A remote harness cannot reach the backend, so when PROPOSER_MCP_PUBLIC_URL is set the download tools return links on
the public URL and this route streams the file from the backend. It is deliberately not a proxy: only the two mapped
download paths are served, the only query parameter forwarded is a validated ``format``, only three response
headers come back, and nothing from the caller (including its Authorization header) is sent to the backend.
"""

from __future__ import annotations

import logging
import re

import httpx
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import config
from .client import ProposerClient

logger = logging.getLogger(__name__)

_ID = r"[0-9a-fA-F-]{36}"
DOCUMENT_PATH = re.compile(rf"/proposals/{_ID}/documents/{_ID}")
PLANNING_PATH = re.compile(rf"/proposals/{_ID}/planning-documents/{_ID}/download")
PLANNING_FORMATS = frozenset({"markdown", "json", "yaml", "svg", "csv"})
FORWARDED_HEADERS = ("content-type", "content-disposition", "content-length")


def public_link(client: ProposerClient, api_path: str, query: str = "") -> str:
    """Link for a backend download path: on the public URL when one is configured, else straight to the backend."""
    public = config.get_public_url()
    if public:
        return f"{public}/files{api_path}{query}"
    return f"{client.base_url}{api_path}{query}"


def backend_http(client: ProposerClient) -> httpx.AsyncClient:
    """The async HTTP client used to stream from the backend (replaced in tests)."""
    # The server's own machine key (NRST-26), as on every other backend call; never the caller's bearer token.
    return httpx.AsyncClient(base_url=client.base_url, timeout=config.get_timeout(),
                             headers={"X-Proposer-Channel": "mcp", **client.auth_headers()}, follow_redirects=False)


def _not_found() -> Response:
    return JSONResponse({"error": "not found"}, status_code=404)


def _map_request(path: str, query: dict[str, str]) -> tuple[str, dict[str, str]] | None:
    """The backend (path, params) for a /files path, or None when it is not one of the mapped downloads."""
    if path.isascii() and DOCUMENT_PATH.fullmatch(path):
        return path, {}
    if path.isascii() and PLANNING_PATH.fullmatch(path):
        fmt = query.get("format")
        if fmt is None:
            return path, {}
        if fmt in PLANNING_FORMATS:
            return path, {"format": fmt}
    return None


def files_route(client: ProposerClient) -> Route:
    """``GET /files/{path:path}``: stream a mapped backend download, forwarding three headers."""

    async def files(request: Request) -> Response:
        mapped = _map_request("/" + request.path_params["path"], dict(request.query_params))
        if mapped is None:
            return _not_found()
        api_path, params = mapped
        http = backend_http(client)
        try:
            upstream = await http.send(
                http.build_request("GET", api_path, params=params, headers={"Accept-Encoding": "identity"}),
                stream=True,
            )
        except httpx.HTTPError as exc:
            await http.aclose()
            logger.warning("files pass-through could not reach the backend: %s", type(exc).__name__)
            return JSONResponse({"error": "backend unreachable"}, status_code=502)

        async def close() -> None:  # idempotent: httpx closes are safe to repeat
            await upstream.aclose()
            await http.aclose()

        async def body():
            # Cleanup lives in the iterator: a mid-stream backend error or a client disconnect skips
            # StreamingResponse's background task, so the finally here is what releases the connection.
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await close()

        headers = {name: upstream.headers[name] for name in FORWARDED_HEADERS if name in upstream.headers}
        return StreamingResponse(body(), status_code=upstream.status_code, headers=headers,
                                 background=BackgroundTask(close))

    return Route("/files/{path:path}", files, methods=["GET"])
