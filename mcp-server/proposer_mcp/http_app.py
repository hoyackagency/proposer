"""Streamable HTTP entry point for the Proposer MCP server, gated by a bearer token.

Extending the app (Tasks 4 and 6): ``create_app`` builds the SDK's Starlette app, then calls
``register_routes(app, client)``. Add new routes there (``app.router.routes.append(Route(...))``); the bearer
middleware wraps the whole app, so every route added is protected. Only ``/healthz`` is open.
"""

from __future__ import annotations

import hmac
import logging

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.transport_security import TransportSecuritySettings

from . import config
from .docs_routes import register_docs
from .files import files_route
from .client import ProposerClient
from .server import build_server

logger = logging.getLogger(__name__)

OPEN_PATHS = frozenset({"/healthz"})
HEALTH_TIMEOUT_SECONDS = 5.0


class BearerAuth:
    """Pure ASGI middleware: every HTTP and WebSocket request needs ``Authorization: Bearer <token>`` except /healthz."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._token = token.encode("utf-8")

    def _authorized(self, scope: Scope) -> bool:
        value = b""
        for name, raw in scope.get("headers", []):
            if name == b"authorization":
                value = raw
                break
        scheme, _, presented = value.partition(b" ")
        if scheme.lower() != b"bearer":
            return False
        return hmac.compare_digest(presented, self._token)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind in ("http", "websocket") and scope.get("path") not in OPEN_PATHS and not self._authorized(scope):
            logger.info("rejected unauthenticated request to %s", scope.get("path"))
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = JSONResponse(
                {"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def probe_backend() -> bool:
    """True when the Proposer backend answers GET /health at its root; any failure is False."""
    try:
        return httpx.get(config.get_backend_root() + "/health", timeout=HEALTH_TIMEOUT_SECONDS).is_success
    except Exception:  # noqa: BLE001 - health must never raise
        return False


async def healthz(request: Request) -> JSONResponse:
    import anyio

    backend = await anyio.to_thread.run_sync(probe_backend)
    return JSONResponse({"ok": backend, "backend": backend}, status_code=200 if backend else 503)


def register_routes(app: Starlette, client: ProposerClient) -> None:
    """Add this server's extra routes: /healthz, /files and the /docs pages."""
    app.router.routes.append(Route("/healthz", healthz, methods=["GET"]))
    app.router.routes.append(files_route(client))
    register_docs(app, client)


def create_app(client: ProposerClient | None = None, token: str | None = None) -> Starlette:
    token = config.validate_token(token) if token is not None else config.get_token()
    client = client or ProposerClient()
    hosts: list[str] = []
    for host in config.get_allowed_hosts():
        hosts += [host, f"{host}:*"]  # the Host header carries the port
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts)
    app = build_server(client).streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security
    )
    register_routes(app, client)
    app.add_middleware(BearerAuth, token=token)
    return app


def main() -> None:
    app = create_app()
    # timeout_keep_alive is the idle time uvicorn keeps a connection open between requests; it is not a request
    # timeout (uvicorn imposes none), so a long tool call is never cut off. 660 s outlasts the ~10 minute write polls
    # so a client can reuse its connection for the next call.
    uvicorn.run(app, host="0.0.0.0", port=config.get_port(), timeout_keep_alive=660)


if __name__ == "__main__":
    main()
