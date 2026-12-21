"""Meeting tools (proxied through the backend, which holds the meeting service's API key).

Internal workspaces only: the API answers 403 to a client or partner workspace."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient
from ._util import compact


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def list_meetings(limit: int = 10, keyword: str | None = None, mine: bool | None = None) -> list:
        """List recent recorded meetings, newest first (id, title, date, duration, participants).
        Internal workspaces only: a client or partner workspace gets 403, so skip the meeting tools there.

        keyword searches titles and spoken words; mine=true limits to meetings you organized.
        Use the returned id with get_meeting or import_meeting_to_proposal.
        """
        params = compact(limit=limit, keyword=keyword, mine=mine)
        return client.get("/integrations/fireflies/meetings", params=params)

    @mcp.tool()
    def get_meeting(meeting_id: str) -> dict:
        """Fetch one recorded meeting (internal workspaces only): title, date, summary (overview, action items, keywords),
        and the full transcript text. Use this to review what was discussed."""
        return client.get(f"/integrations/fireflies/meetings/{meeting_id}")

    @mcp.tool()
    def import_meeting_to_proposal(proposal_id: str, meeting_id: str) -> dict:
        """Import a recorded meeting's transcript onto a proposal as discovery input (internal workspaces only;
        a client or partner workspace gets 403).

        Stores the transcript against the proposal and returns it. Afterwards you can call
        write_proposal_from_input with the returned transcript_text, or analyze it into Q&A.
        """
        return client.post(
            "/integrations/fireflies/import",
            json={"proposal_id": proposal_id, "transcript_id": meeting_id},
        )
