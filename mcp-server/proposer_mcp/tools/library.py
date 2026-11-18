"""The options library: get_proposal_library (tool) and proposer://library (resource)."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient
from ..library import build_library, render_markdown


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def get_proposal_library(offering_key: str | None = None) -> dict:
        """Every argument of create_proposal, update_proposal, write_proposal_from_input and generate_document with
        what an omitted argument becomes (effective), where that comes from (source: tool, offering, app or writer),
        plus live choices (offerings, campaigns, MSA templates, prepared-by name), payment term shapes and ready-made
        recipes. Built live from the backend, so it never goes stale. Pass offering_key to see what that offering
        changes. Rows with exposed false are proposal settings the tool cannot send (set them with update_proposal)."""
        return build_library(mcp, client, offering_key)

    @mcp.resource("proposer://library", name="proposal_library", mime_type="text/markdown",
                  description="The proposal options library (same content as get_proposal_library) as Markdown.")
    def proposal_library_resource() -> str:
        return render_markdown(build_library(mcp, client))
