"""Discovery interview tools (the guided question path)."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def interview_status(proposal_id: str) -> dict:
        """Discovery progress for a proposal: answered_count, total_count, the next_question, and
        whether the interview is complete. Call this to know what to ask the user next."""
        return client.get(f"/proposals/{proposal_id}/interview/status")

    @mcp.tool()
    def answer_interview_question(proposal_id: str, answer: str) -> dict:
        """Submit the answer to the current discovery question and advance to the next one.

        The question being answered is whichever interview_status reported as next_question.
        """
        return client.post(f"/proposals/{proposal_id}/interview/answer", json={"answer": answer})
