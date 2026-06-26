"""Read-only reference tools: dashboard and contract (MSA) templates."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def dashboard_summary() -> dict:
        """Pipeline overview: totals, pricing-method breakdown, top clients, and recent proposals."""
        return client.get("/dashboard/summary")

    @mcp.tool()
    def list_msa_templates() -> list:
        """List available contract (MSA) templates with filename, label, and which is the default."""
        return client.get("/msa-templates")

    @mcp.tool()
    def get_msa_template(filename: str) -> dict:
        """Return the raw markdown content of one contract template by filename."""
        return client.get(f"/msa-templates/{filename}")

    @mcp.tool()
    def preview_msa_template(filename: str, client_id: str | None = None) -> dict:
        """Preview a contract with client placeholders filled in.

        Pass a client_id to populate that client's name/address, or omit it to use sample values.
        Useful for catching broken placeholders before generating a proposal.
        """
        params = {"client_id": client_id} if client_id else None
        return client.get(f"/msa-templates/{filename}/preview", params=params)
