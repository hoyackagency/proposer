"""Layout kit: queue it and read its state. The PDF export never waits for it."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def prepare_layout(proposal_id: str) -> dict:
        """Queue the layout kit for the proposal's final draft (standard proposals only).

        The layout kit is what lets the PDF fill a short page well: section-tied charts and tables, a
        tightened section, a held-back filler section or a pull line, prepared by the layout editor.
        Proposer queues a kit itself when the review settles (also when automatic review is off),
        whenever the final draft changes and when the engine offer changes, so call this only to prepare
        one on demand. Returns 202 {run_id, state: "running"} at once. The
        export never waits for the kit: a PDF exported without a ready kit gets the cover, the break
        rules and the deterministic fit only. Poll get_layout_status until state is ready or failed.
        409 means a review or owner-answer pass is running, the proposal is not a standard proposal,
        or there is no completed draft yet.
        """
        return client.post(f"/proposals/{proposal_id}/layout/prepare")

    @mcp.tool()
    def get_layout_status(proposal_id: str) -> dict:
        """Return the layout kit's state for the proposal's current draft.

        {state, run_id, prepared_at, counts, declined, error}. state is ready (a kit prepared for this
        very draft will be used by the next PDF export), running (queued or being prepared), stale (the
        newest kit belongs to an earlier draft and is ignored), failed (the newest run failed or
        nothing in it passed acceptance; error says why) or absent (no kit was ever prepared).
        counts is {candidates, tightened, fillers, pull_lines}: what the kit holds. declined lists
        [{item, reason}], what the acceptance check dropped. A failed re-preparation shows in error
        while a still-valid kit keeps serving the export.
        """
        return client.get(f"/proposals/{proposal_id}/layout")
