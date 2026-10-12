"""Document generation and retrieval tools."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient

_FORMATS = {"docx", "markdown", "pdf"}


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def generate_document(proposal_id: str, format: str = "docx") -> dict:
        """Generate a deliverable from the current draft. format is docx, markdown, or pdf.

        Returns the generated-document record (id, filename, format). The selected MSA/contract is
        appended after the executive summary. Use get_document_download_url to share the file.
        Fails with 409 ("Automatic review in progress; the finalized draft will be ready shortly.")
        only while the one-time automatic review of the latest draft is in progress: poll
        get_review_status until terminal is true and retry. It is never blocked after that, whatever
        the review verdict.
        """
        fmt = format.lower().strip()
        if fmt not in _FORMATS:
            raise ValueError(f"format must be one of {sorted(_FORMATS)}, got {format!r}")
        return client.post(f"/proposals/{proposal_id}/documents/{fmt}")

    @mcp.tool()
    def list_documents(proposal_id: str) -> list:
        """List the generated documents for a proposal."""
        return client.get(f"/proposals/{proposal_id}/documents")

    @mcp.tool()
    def get_document_preview(proposal_id: str) -> str:
        """Return the rendered HTML preview of the current proposal for in-chat review."""
        return client.get(f"/proposals/{proposal_id}/documents/preview")

    @mcp.tool()
    def get_document_download_url(proposal_id: str, document_id: str) -> dict:
        """Build the direct download URL for a previously generated document (to share with the user)."""
        return {"url": f"{client.base_url}/proposals/{proposal_id}/documents/{document_id}"}
