"""Document generation and retrieval tools."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..client import ProposerClient
from ..files import public_link

_FORMATS = {"docx", "markdown", "pdf"}


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def generate_document(proposal_id: str, format: str = "docx", force: bool = False, without_cover: bool = False) -> dict:
        """Generate a deliverable from the current draft. format is docx, markdown, or pdf.

        Every export runs the export check (placeholders, missing MSA fields, Upwork-safe leaks, raw markdown,
        total and payment-term contradictions, internal pricing wording). A blocking problem fails with
        "export blocked" and the list of findings: fix the draft with update_draft and retry. Pass force=true only
        when the owner has decided to export anyway; the override is recorded on the document.
        Returns the generated-document record (id, filename, format, check_report with any warnings).
        For a PDF, check_report.layout is the layout report: every page's fill, the repairs made, the pages left
        under 75% with the reason, and the client-facing wording the layout pass placed (tightened sections,
        fillers, pull lines, action titles). Show the placed wording to the owner before sending.
        Fails with 409 while the one-time automatic review of the latest draft is in progress: poll
        get_review_status until terminal is true and retry. Where covers are made automatically, a PDF or Word file also
        fails with 409 while the cover picture is not ready (code cover_not_ready): wait for it, or pass
        without_cover=true when the owner is fine with a file that has no cover picture.
        """
        fmt = format.lower().strip()
        if fmt not in _FORMATS:
            raise ToolError(f"format must be one of {sorted(_FORMATS)}, got {format!r}")
        flags = {name: "true" for name, on in (("force", force), ("without_cover", without_cover)) if on}
        return client.post(f"/proposals/{proposal_id}/documents/{fmt}", params=flags or None)

    @mcp.tool()
    def check_document(proposal_id: str, format: str = "pdf") -> dict:
        """Dry-run the export check without saving a document. Returns {findings: [{id, severity, section,
        message, excerpt}], ...}. Use it before generate_document to see blocking problems and warnings.
        For a PDF the result also has the layout report under its top-level `layout` key (generate_document returns the
        same report as check_report.layout): every page's fill, the repairs made, the pages left under 75% with the reason, and the client-facing wording the
        layout pass placed (tightened sections, fillers, pull lines, action titles).
        Show the placed wording to the owner before sending."""
        fmt = format.lower().strip()
        if fmt not in _FORMATS:
            raise ToolError(f"format must be one of {sorted(_FORMATS)}, got {format!r}")
        return client.post(f"/proposals/{proposal_id}/documents/check", params={"format": fmt})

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
        """Build the direct download URL for a previously generated document (to share with the user).

        A document listed with superseded_by set answers 410 at that URL: a later pre-WS15 export (the superseded_by
        row, possibly of another proposal) wrote over its file, so this export's own content is gone."""
        return {"url": public_link(client, f"/proposals/{proposal_id}/documents/{document_id}")}
