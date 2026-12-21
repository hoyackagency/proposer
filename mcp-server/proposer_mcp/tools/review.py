"""Automatic adversarial review: status polling and the Markdown report.

Every new writer draft gets one automatic review (16 reviewers: CEO, CFO, COO and CTO lenses
across four models). The writer then makes one master revision within what your workspace offers, and
that revision becomes the final draft. There is no second review. Status and report tools only read;
the owner can answer owner_needed claims and apply the answers in one bounded pass.
"""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient
from ._util import compact


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def get_review_status(proposal_id: str, run_id: str | None = None) -> dict:
        """Return the state of the one-time automatic review of the latest draft (or of run_id).

        Poll this once get_write_job reports the write completed (write_proposal / write_proposal_from_input only queue it), until terminal is true. One review
        plus one master revision usually takes 15-30 minutes once the panel starts (the master revision
        alone may take up to 30), not counting time queued behind other reviews; polling every 30-60
        seconds is enough. The panel's 90-minute time budget counts from when the panel starts, not
        from when the draft was queued; stop about 100 minutes after the status first showed running.
        status is queued (waiting, possibly behind other reviews), running or revising while in
        progress (draft_running while the writer is still writing). If held is set on a queued review,
        a model switch is pending and the review starts once it is applied; tell the owner, and keep
        polling. Terminal statuses: completed,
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
        (not word for word from the reviewed draft), by the master revision and by every completed
        owner-answer pass. The revision's edit guard is a backstop, not a
        proof, so authored_count > 0 means the owner should read the new wording before sending:
        get_review_report lists it under "New wording to check before sending". The proposal stays
        a draft until the owner sends it.
        commitment_flags is the number of the writer's own sentences that the commitment auditor
        (a second structured call through the writer's model, after the edit guard) judged to add a
        price, payment term, discount, guarantee, quantity, scope or other commitment your company has not
        offered; each one was removed before saving (for a prose section, that section's whole
        edit). If the auditor fails, times out or answers invalidly, nothing is saved:
        revision_status is failed with error "commitment audit unavailable" and the reviewed draft
        stays final.
        verdict and score describe the single review round and are informational only: they never
        block export or set the draft status. verdict is PASS, CONCERNS or BLOCKED. run_id may be the
        reviewed draft or its master revision.

        owner_needed is complete (no cap): every claim that needs an owner decision or evidence, each
        {cluster_key, severity, section, summary, rationale, reviewers, members, answer, answer_status}.
        answer_status is unanswered, pending (answered, not yet applied), applied or still_needed (the
        answer pass applied it and the claim still needs the owner). Record an answer with
        answer_review_cluster(cluster_key) and apply them with apply_review_answers.
        answers is {answered, pending, owner_needed, owner_needed_answered, can_apply, last_pass}:
        answered counts every answered claim of the review, owner_needed_answered the owner_needed
        claims that carry an answer ("N of M answered" is owner_needed_answered of owner_needed).
        last_pass is null or {id, status (queued, running, completed, no_changes, failed), run_id,
        counts, error, authored_sentences, authored_count}; authored_sentences is the new wording a
        completed pass saved (each {section, sentence}), for the owner to read before sending. After
        apply_review_answers, poll until answers.last_pass.status is completed, no_changes or failed;
        finalized_run_id follows the latest completed pass. While a pass is queued or running, exports
        and draft edits return 409. The answer pass is one bounded writer pass plus the commitment
        auditor; it never starts another review, and it is refused if the draft was edited after the
        review.
        """
        return client.get(f"/proposals/{proposal_id}/automatic-review", params=compact(run_id=run_id))

    @mcp.tool()
    def get_review_report(proposal_id: str, panel_id: str) -> str:
        """Return the Markdown report of one adversarial review panel.

        panel_id comes from get_review_status. The report lists each reviewer's status, the findings
        with severity, evidence and required fix, the review round's verdict and score
        (informational), and the master revision: findings applied, findings declined as outside
        your company's offer (with the offer basis), findings that need the owner, the edited sections,
        and "New wording to check before sending" (the sentences the writer wrote itself, for the
        owner to read before the proposal is sent). Each owner-answer pass gets its own section
        ("Owner-answer pass N": status, decisions per claim, edits, new wording, commitment audit,
        error); "Finalized draft" names the latest completed pass's draft when there is one.
        """
        return client.get(f"/proposals/{proposal_id}/adversarial-reviews/{panel_id}/report")

    @mcp.tool()
    def answer_review_cluster(proposal_id: str, panel_id: str, cluster_key: str, answer: str) -> dict:
        """Record the owner's answer to one owner_needed claim of a finished review.

        cluster_key is the claim's key from get_review_status owner_needed (panel_id comes from the
        same status). answer is the owner's own words: a decision or evidence the writer may use;
        an empty string clears the answer. Returns {recorded, cluster_key, members, answer_status}.
        answer_status then shows as pending in get_review_status until apply_review_answers runs.
        Recording an answer changes nothing in the draft and never starts another review. 404 means
        an unknown claim; 409 means the review is not finished yet.
        """
        return client.post(
            f"/proposals/{proposal_id}/adversarial-reviews/{panel_id}/clusters/{cluster_key}/answer",
            json={"answer": answer},
        )

    @mcp.tool()
    def apply_review_answers(proposal_id: str, panel_id: str) -> dict:
        """Apply the recorded owner answers to the draft in one bounded writer pass.

        Returns 202 {pass_id, status: "queued"}. The pass is one writer pass plus the commitment
        auditor and never starts another review. Poll get_review_status until
        answers.last_pass.status is completed, no_changes or failed; finalized_run_id then follows the
        latest completed pass, and each claim's answer_status becomes applied or still_needed (see
        owner_needed, keyed by cluster_key). While the pass is queued or running, exports and draft
        edits return 409. 409 is also returned when: the review is still running; there are no new
        owner answers to apply; a pass is already running; automatic review processing is off (no
        worker runs passes); or the draft changed after the review (an edit or a new draft), because
        owner answers apply only to the reviewed draft: start a new review in the Proposer UI, or
        revert the edit.
        """
        return client.post(f"/proposals/{proposal_id}/adversarial-reviews/{panel_id}/answers/apply")
