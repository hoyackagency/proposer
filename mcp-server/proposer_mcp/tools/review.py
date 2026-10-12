"""Automatic adversarial review: status polling and the Markdown report.

Every new writer draft gets one automatic review (16 reviewers: CEO, CFO, COO and CTO lenses
across four models). The writer then makes one master revision within what Hoyack offers, and
that revision becomes the final draft. There is no second review. These tools only read.
"""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient
from ._util import compact


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def get_review_status(proposal_id: str, run_id: str | None = None) -> dict:
        """Return the state of the one-time automatic review of the latest draft (or of run_id).

        Poll this after write_proposal / write_proposal_from_input until terminal is true. One review
        plus one master revision usually takes 5-10 minutes once the panel starts, not counting time
        queued behind other reviews; polling every 30-60 seconds is enough. The panel's time budget
        counts from when the panel starts, not from when the draft was queued.
        status is queued (waiting, possibly behind other reviews), running or revising while in
        progress (draft_running while the writer is still writing). Terminal statuses: completed,
        failed, cancelled, blocked, superseded (a newer draft replaced this one), disabled,
        not_requested, draft_failed. disabled means automatic review was off when the draft was
        written: the draft is final and never reviewed later, even after review is switched back on
        (the owner can start a review manually in the Proposer UI). failed with no valid reviews
        (valid_reviews 0) leaves the draft final and unrevised; its one-time review can be started
        again manually by the owner. Once terminal, get_latest_draft returns the finalized draft and
        generate_document works.

        Useful fields: revision_status (not_needed, applied, no_applicable_changes, failed, skipped),
        revision_run_id (the master revision, when applied), finalized_run_id and
        finalized_is_current (false once a later edit replaced the finalized draft), decisions
        (counts of applied, declined_outside_offer, owner_needed, not_sent findings), owner_needed
        (findings that need an owner decision or evidence), panel_id (for get_review_report), error.
        authored_count is the number of sentences the writer wrote itself in the finalized draft
        (not word for word from the reviewed draft). The revision's edit guard is a backstop, not a
        proof, so authored_count > 0 means the owner should read the new wording before sending:
        get_review_report lists it under "New wording to check before sending". The proposal stays
        a draft until the owner sends it.
        commitment_flags is the number of the writer's own sentences that the commitment auditor
        (a second structured call through the writer's model, after the edit guard) judged to add a
        price, payment term, discount, guarantee, quantity, scope or other commitment Hoyack has not
        offered; each one was removed before saving (for a prose section, that section's whole
        edit). If the auditor fails, times out or answers invalidly, nothing is saved:
        revision_status is failed with error "commitment audit unavailable" and the reviewed draft
        stays final.
        verdict and score describe the single review round and are informational only: they never
        block export or set the draft status. run_id may be the reviewed draft or its master revision.
        """
        return client.get(f"/proposals/{proposal_id}/automatic-review", params=compact(run_id=run_id))

    @mcp.tool()
    def get_review_report(proposal_id: str, panel_id: str) -> str:
        """Return the Markdown report of one adversarial review panel.

        panel_id comes from get_review_status. The report lists each reviewer's status, the findings
        with severity, evidence and required fix, the review round's verdict and score
        (informational), and the master revision: findings applied, findings declined as outside
        Hoyack's offer (with the offer basis), findings that need the owner, the edited sections,
        and "New wording to check before sending" (the sentences the writer wrote itself, for the
        owner to read before the proposal is sent).
        """
        return client.get(f"/proposals/{proposal_id}/adversarial-reviews/{panel_id}/report")
