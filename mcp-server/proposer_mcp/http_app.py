"""Streamable HTTP entry point for the Proposer MCP server, gated by the MCP token or a Proposer API key.

Extending the app (Tasks 4 and 6): ``create_app`` builds the SDK's Starlette app, then calls
``register_routes(app, client)``. Add new routes there (``app.router.routes.append(Route(...))``); the bearer
middleware wraps the whole app, so every route added is protected. Only ``/healthz`` is open.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections.abc import Callable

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
from .client import ProposerClient, caller_key
from .server import build_server

logger = logging.getLogger(__name__)

OPEN_PATHS = frozenset({"/healthz"})
HEALTH_TIMEOUT_SECONDS = 5.0


API_KEY_PREFIX = b"prop_"
KEY_OK_SECONDS = 60.0  # a revoked key stops working here within this long
KEY_BAD_SECONDS = 10.0


def verify_api_key(key: str) -> bool:
    """True when the Proposer API, with sign-in on, accepts this `prop_` key (GET /session answers auth "on").

    An API with sign-in off accepts anything, so it cannot vouch for a key: then only the MCP token gets in."""
    try:
        response = httpx.get(
            config.get_base_url() + "/session",
            headers={"Authorization": f"Bearer {key}", "X-Proposer-Channel": "mcp"},
            timeout=HEALTH_TIMEOUT_SECONDS,
        )
        return response.status_code == 200 and response.json().get("auth") == "on"
    except Exception:  # noqa: BLE001 - an unreachable API means the key is not verified
        return False


class BearerAuth:
    """Pure ASGI middleware: every HTTP and WebSocket request except /healthz needs one of

    - ``Authorization: Bearer <PROPOSER_MCP_TOKEN>``: calls the API as this server's own key, or
    - a Proposer API key (``prop_...``) as ``Authorization: Bearer prop_...`` or ``X-API-Key: prop_...``: the API must
      accept it, and every backend call for that request then runs as that key (its organization and role).

    Keys in the URL are not read: query strings end up in access logs."""

    def __init__(self, app: ASGIApp, token: str, verify: Callable[[str], bool] = verify_api_key) -> None:
        self.app = app
        self._token = token.encode("utf-8")
        self._verify = verify
        self._seen: dict[str, tuple[bool, float]] = {}

    @staticmethod
    def _presented(scope: Scope) -> bytes:
        bearer = api_key = b""
        for name, raw in scope.get("headers", []):
            if name == b"authorization" and not bearer:
                scheme, _, value = raw.partition(b" ")
                if scheme.lower() == b"bearer":
                    bearer = value.strip()
            elif name == b"x-api-key" and not api_key:
                api_key = raw.strip()
        return bearer or api_key

    async def _key_ok(self, key: str) -> bool:
        import anyio

        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        now = time.monotonic()
        cached = self._seen.get(digest)
        if cached and cached[1] > now:
            return cached[0]
        ok = await anyio.to_thread.run_sync(self._verify, key)
        self._seen[digest] = (ok, now + (KEY_OK_SECONDS if ok else KEY_BAD_SECONDS))
        return ok

    async def _caller(self, scope: Scope) -> tuple[bool, str | None]:
        """(allowed, the caller's API key or None for the MCP token)."""
        presented = self._presented(scope)
        if not presented:
            return False, None
        if hmac.compare_digest(presented, self._token):
            return True, None
        if presented.startswith(API_KEY_PREFIX):
            key = presented.decode("utf-8", "replace")
            if await self._key_ok(key):
                return True, key
        return False, None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket") or scope.get("path") in OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        allowed, key = await self._caller(scope)
        if not allowed:
            logger.info("rejected unauthenticated request to %s", scope.get("path"))
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = JSONResponse(
                {"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )
            await response(scope, receive, send)
            return
        reset = caller_key.set(key)
        try:
            await self.app(scope, receive, send)
        finally:
            caller_key.reset(reset)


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


def create_app(
    client: ProposerClient | None = None, token: str | None = None, verify: Callable[[str], bool] = verify_api_key
) -> Starlette:
    token = config.validate_token(token) if token is not None else config.get_token()
    client = client or ProposerClient()
    hosts: list[str] = []
    for host in config.get_allowed_hosts():
        hosts += [host, f"{host}:*"]  # the Host header carries the port
    if config.allow_any_host():
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    else:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts)
    app = build_server(client).streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security
    )
    register_routes(app, client)
    app.add_middleware(BearerAuth, token=token, verify=verify)
    return app


def main() -> None:
    app = create_app()
    # timeout_keep_alive is the idle time uvicorn keeps a connection open between requests; it is not a request
    # timeout (uvicorn imposes none), so a long tool call is never cut off. 660 s outlasts the ~10 minute write polls
    # so a client can reuse its connection for the next call.
    uvicorn.run(app, host="0.0.0.0", port=config.get_port(), timeout_keep_alive=660)


if __name__ == "__main__":
    main()
