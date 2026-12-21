"""Served docs: the usage guide (with a generated tool index), the proposal SKILL.md and the options library.

All routes in this module require a bearer. The separate connection guide is public when OAuth is enabled. Nothing here reads the token. The usage guide
and SKILL.md are package data (``proposer_mcp/docs/USAGE.md`` and ``SKILL.md``);
the tool index and the library are generated from the registered tools and the live backend, never written by hand.
"""

from __future__ import annotations

import html
import json
import logging
from pathlib import Path

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .client import ProposerClient
from .library import build_library, render_markdown

logger = logging.getLogger(__name__)

DOCS_DIR = Path(__file__).resolve().parent / "docs"  # package data, shipped in the wheel
USAGE_PATH = DOCS_DIR / "USAGE.md"
SKILL_PATH = DOCS_DIR / "SKILL.md"
MARKDOWN = "text/markdown; charset=utf-8"


def read_usage() -> str:
    return USAGE_PATH.read_text(encoding="utf-8")


def read_skill_bytes() -> bytes:
    return SKILL_PATH.read_bytes()


def tool_index(server) -> str:
    """Markdown table of every registered tool: name and the first line of its docstring."""
    rows = ["| tool | what it does |", "|---|---|"]
    for info in sorted(server._tool_manager.list_tools(), key=lambda t: t.name):
        first = (info.description or "").strip().splitlines()[0] if (info.description or "").strip() else ""
        rows.append(f"| `{info.name}` | {first.replace('|', '/')} |")
    return "\n".join(rows) + "\n"


def usage_markdown(server) -> str:
    return f"{read_usage().rstrip()}\n\n## Tool index\n\nGenerated from the registered tools.\n\n{tool_index(server)}"


def _html(title: str, markdown: str) -> HTMLResponse:
    body = (f"<!doctype html><html><head><meta charset=\"utf-8\"><title>{html.escape(title)}</title>"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"></head><body>"
            f"<pre style=\"white-space:pre-wrap;font:14px/1.5 monospace;max-width:100ch;margin:1rem auto;padding:0 1rem\">"
            f"{html.escape(markdown)}</pre></body></html>")
    return HTMLResponse(body)


def docs_routes(client: ProposerClient) -> list[Route]:
    from .server import build_server  # late: server imports the tools, which import this module

    server = build_server(client)  # only its tool registry is read

    def library_text(offering_key: str | None = None) -> dict:
        return build_library(server, client, offering_key)

    async def library_or_error(request: Request):
        try:
            return await anyio.to_thread.run_sync(library_text, request.query_params.get("offering_key"))
        except Exception as exc:  # noqa: BLE001 - the backend being down must not 500 the docs
            logger.warning("library route failed: %s", type(exc).__name__)
            return JSONResponse({"error": f"library unavailable: {exc}"}, status_code=502)

    async def usage_md(request: Request) -> Response:
        return Response(usage_markdown(server), media_type=MARKDOWN)

    async def usage_html(request: Request) -> Response:
        return _html("Proposer MCP usage", usage_markdown(server))

    async def skill_md(request: Request) -> Response:
        return Response(read_skill_bytes(), media_type=MARKDOWN)

    async def skill_html(request: Request) -> Response:
        return _html("proposer-generate-proposal", read_skill_bytes().decode("utf-8"))

    async def library_md(request: Request) -> Response:
        lib = await library_or_error(request)
        return lib if isinstance(lib, Response) else Response(render_markdown(lib), media_type=MARKDOWN)

    async def library_html(request: Request) -> Response:
        lib = await library_or_error(request)
        return lib if isinstance(lib, Response) else _html("Proposal options library", render_markdown(lib))

    async def library_json(request: Request) -> Response:
        lib = await library_or_error(request)
        return lib if isinstance(lib, Response) else Response(json.dumps(lib, default=str), media_type="application/json")

    return [
        Route("/docs", usage_html, methods=["GET"]),
        Route("/docs.md", usage_md, methods=["GET"]),
        Route("/docs/skill", skill_html, methods=["GET"]),
        Route("/docs/skill.md", skill_md, methods=["GET"]),
        Route("/docs/library", library_html, methods=["GET"]),
        Route("/docs/library.md", library_md, methods=["GET"]),
        Route("/docs/library.json", library_json, methods=["GET"]),
    ]


def register_docs(app: Starlette, client: ProposerClient) -> None:
    app.router.routes.extend(docs_routes(client))
