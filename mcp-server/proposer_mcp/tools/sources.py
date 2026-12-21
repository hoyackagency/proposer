"""Read and review tools for a proposal's meeting recordings and sources, and a tool to add a notes source.

Meeting recordings are for internal workspaces only (the API answers 403 to a client or partner workspace). Recordings
are uploaded and started only by the owner in the Proposer UI (the Start button runs GPU work). This module
has no tool that uploads, imports, starts, cancels, retries or reconciles a recording. A notes source is plain text
the caller supplies (a SOW, call notes); adding one starts no model or recording work. Path arguments are UUIDs so a
value cannot carry path text to another route.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from ..client import ProposerClient
from ._util import compact

TEXT_LIMIT = 2000


def _truncate(row: Any) -> Any:
    if not isinstance(row, dict) or not isinstance(row.get("text"), str):
        return row
    text = row["text"]
    full = row.get("chars", len(text))
    return {**row, "text": text[:TEXT_LIMIT], "chars": full, "text_truncated": len(text) > TEXT_LIMIT}


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def list_recordings(proposal_id: UUID) -> Any:
        """List the proposal's meeting recordings with their processing status. Internal workspaces only: a client or
        partner workspace gets 403 (meeting recordings are not part of its plan), so skip this tool there. Read only:
        recordings are uploaded and started only by the owner in the app."""
        return client.get(f"/proposals/{str(proposal_id)}/recordings")

    @mcp.tool()
    def list_sources(proposal_id: UUID) -> Any:
        """List the proposal's sources (recording transcripts, documents, notes). Each source's text is cut to 2,000
        characters here; chars is the full length and text_truncated says whether it was cut. Use
        get_definition_preview for the full composed text."""
        rows = client.get(f"/proposals/{str(proposal_id)}/sources")
        return [_truncate(row) for row in rows] if isinstance(rows, list) else rows

    @mcp.tool()
    def add_note_source(proposal_id: UUID, title: str, text: str, supersedes_id: UUID | None = None,
                        selected: bool | None = None) -> Any:
        """Add a notes source (plain text such as a SOW or call notes) to the proposal; the proposal becomes
        source-backed. Omit selected and a new note starts selected, or a revision keeps its predecessor's choice;
        pass selected=false for text to review before it reaches the definition. To revise a note, pass the latest
        version's id as supersedes_id (the old version is deselected; 409 if it was already revised). Starts no model
        or recording work. Then get_definition_preview and create_definition_snapshot."""
        body: dict[str, Any] = {"title": title, "text": text}
        body.update(compact(supersedes_id=str(supersedes_id) if supersedes_id else None, selected=selected))
        return client.post(f"/proposals/{str(proposal_id)}/sources/notes", json=body)

    @mcp.tool()
    def review_source(proposal_id: UUID, source_id: UUID, reviewed: bool | None = None, selected: bool | None = None,
                      archived: bool | None = None) -> Any:
        """Mark a source reviewed, include or exclude it (selected), or archive it. A transcript can only be
        selected after it is reviewed; the API answers 409 otherwise. Review only after reading the text."""
        return client.patch(f"/proposals/{str(proposal_id)}/sources/{str(source_id)}",
                            json=compact(reviewed=reviewed, selected=selected, archived=archived))

    @mcp.tool()
    def get_definition_preview(proposal_id: UUID) -> Any:
        """Preview the writer input composed from the selected, reviewed sources: the full text, the manifest,
        definition_hash and chars. Pass definition_hash to create_definition_snapshot."""
        return client.get(f"/proposals/{str(proposal_id)}/definition")

    @mcp.tool()
    def create_definition_snapshot(proposal_id: UUID, expected_hash: str) -> Any:
        """Freeze the previewed definition as a snapshot. expected_hash is the definition_hash from
        get_definition_preview; the API answers 409 if the sources changed since. Pass the returned id to
        write_proposal_from_input as definition_snapshot_id."""
        return client.post(f"/proposals/{str(proposal_id)}/definition/snapshots", json={"expected_hash": expected_hash})
