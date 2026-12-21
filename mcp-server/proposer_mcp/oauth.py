"""Public MCP discovery and a bounded relay to the configured authorization service."""
import asyncio
import re
from urllib.parse import urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import config
from .docs_routes import DOCS_DIR, _html

RESOURCE = "/.well-known/oauth-protected-resource"
SERVER = "/.well-known/oauth-authorization-server"
UPSTREAM = {SERVER: "metadata", "/authorize": "authorize", "/register": "register",
            "/token": "token", "/revoke": "revoke"}
PUBLIC = {*UPSTREAM, RESOURCE, RESOURCE + "/mcp", "/docs/connect"}
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type"}
MAX_REQUEST = 16 * 1024
MAX_RESPONSE = 256 * 1024


def oauth_enabled() -> bool:
    if not config.get_oauth_secret():
        return False
    origin = config.get_public_url() or ""
    consent = config.get_consent_url()
    try:
        for address in (origin, consent):
            parts = urlsplit(address)
            if (not re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:/[^\s"\\?#]*)?', address)
                    or not parts.hostname or parts.port == 0 or not address.isascii()):
                return False
        return not urlsplit(origin).path
    except ValueError:
        return False


def challenge_header() -> str:
    if oauth_enabled():
        return f'Bearer resource_metadata="{config.get_public_url()}{RESOURCE}/mcp", scope="proposals"'
    return "Bearer"


def host_allowed(scope) -> bool:
    hosts = [value.decode("latin-1").lower() for name, value in scope["headers"] if name == b"host"]
    if len(hosts) != 1:
        return False
    domain, sep, port = hosts[0].partition(":")
    if not domain or (sep and not re.fullmatch("[0-9]{1,5}", port)):
        return False
    return config.allow_any_host() or domain in {host.lower() for host in config.get_allowed_hosts()}


async def _send(message):
    # No downstream cookies, env proxy, redirects, shared client state or URL logging.
    async with httpx.AsyncHTTPTransport(retries=0) as transport:
        answer = await transport.handle_async_request(message)
        try:
            if answer.headers.get("content-encoding", "identity") != "identity":
                raise ValueError("Unexpected encoding")
            data = bytearray()
            async for chunk in answer.aiter_bytes():
                if len(data) + len(chunk) > MAX_RESPONSE:
                    raise ValueError("Authorization response too large")
                data.extend(chunk)
            headers = {k: v for k, v in answer.headers.items() if k in {
                "content-type", "cache-control", "www-authenticate", "location", "retry-after"}}
            return Response(bytes(data), status_code=answer.status_code, headers=headers)
        finally:
            await answer.aclose()


async def public(request: Request):
    path = request.url.path
    if path != "/docs/connect" and not oauth_enabled():
        return Response(status_code=404)
    origin = config.get_public_url()
    if request.method == "OPTIONS":
        return Response(status_code=204, headers=CORS)
    if path == "/docs/connect":
        if not origin or not oauth_enabled():
            return Response(status_code=404)
        guide = (DOCS_DIR / "CONNECT.md").read_text(encoding="utf-8")
        return _html("Connect your assistant", guide.replace("{address}", origin + "/mcp"))
    if path in (RESOURCE, RESOURCE + "/mcp"):
        return JSONResponse({"resource": origin + "/mcp", "authorization_servers": [origin],
                             "scopes_supported": ["proposals", "setup"],
                             "resource_documentation": origin + "/docs/connect"}, headers=CORS)
    cors = {} if path == "/authorize" else CORS
    headers = {"X-Proposer-OAuth-Secret": config.get_oauth_secret(), "X-Proposer-OAuth-Issuer": origin,
               "X-Proposer-OAuth-Consent": config.get_consent_url(), "Accept-Encoding": "identity"}
    body = bytearray()
    query = request.scope["query_string"]
    if len(query) > MAX_REQUEST:
        return Response(status_code=414, headers=cors)
    if request.method == "POST":
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_REQUEST:
                return Response(status_code=413, headers=cors)
            body.extend(chunk)
        media = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media != ("application/json" if path == "/register" else "application/x-www-form-urlencoded"):
            return Response(status_code=415, headers=cors)
        headers["Content-Type"] = media
        authorization = request.headers.get("authorization", "")
        if path in ("/token", "/revoke") and authorization.lower().startswith("basic "):
            headers["Authorization"] = authorization
    url = httpx.URL(config.get_base_url() + "/oauth/as/" + UPSTREAM[path])
    try:
        if path == "/authorize":
            url = url.copy_with(query=query)
        message = httpx.Request(request.method, url, headers=headers, content=bytes(body))
        async with asyncio.timeout(15):
            answer = await _send(message)
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, OSError):
        answer = JSONResponse({"error": "temporarily_unavailable"}, status_code=503)
    answer.headers.update(cors)
    if path != SERVER:
        answer.headers["Cache-Control"] = "no-store"
        answer.headers["Referrer-Policy"] = "no-referrer"
    return answer


def register(app):
    if oauth_enabled():
        for path in sorted(PUBLIC):
            methods = ["POST", "OPTIONS"] if path in ("/token", "/register", "/revoke") else ["GET", "OPTIONS"]
            if path in ("/authorize", "/docs/connect"):
                methods = ["GET"]
            app.router.routes.append(Route(path, public, methods=methods))
