"""Authoring tools: enrichment agents, the proposal writer, and draft editing."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..client import ProposerClient
from ._util import compact

# A write or a section regeneration runs on the server as several Hermes calls in a row (a government write at the
# defaults takes about 15-20 minutes). The tool waits as long as one such call may: 1800 s, mirroring Proposer's
# hermes_timeout_seconds (one 1500 s gateway attempt plus a short retry), not the client's 600-second default. A write
# still running then is reported as still running (poll), never retried.
WRITE_TIMEOUT_SECONDS = 1800


def _writer_options(
    *,
    target_budget: float | None,
    adversarial_constraints: str | None,
    pricing_method: str | None,
    billing_rate_override: float | None,
    force_llm: bool,
    allow_research_plan: bool,
    research_mode: str | None,
    hermes_profile: str | None,
    engagement_kind: str | None,
    planning_tier: str | None,
    planning_scope_override: dict | None,
    include_exhibits: bool | None = None,
) -> dict[str, Any]:
    return compact(
        target_budget=target_budget,
        adversarial_constraints=adversarial_constraints,
        pricing_method=pricing_method,
        billing_rate_override=billing_rate_override,
        force_llm=force_llm,
        allow_research_plan=allow_research_plan,
        research_mode=research_mode,
        hermes_profile=hermes_profile,
        engagement_kind=engagement_kind,
        planning_tier=planning_tier,
        planning_scope_override=planning_scope_override,
        include_exhibits=include_exhibits or None,
    )


WRITE_JOB_HINT = (
    "The write runs in the background. Poll get_write_job every 30-60 s until status is completed or failed, "
    "then poll get_review_status."
)


def _queue_write(client: ProposerClient, path: str, body: dict) -> dict:
    """Queue a background write job (202) and return it with the polling hint."""
    job = client.post(path, json=body, params={"background": "true"})
    return {**job, "next": WRITE_JOB_HINT} if isinstance(job, dict) else job


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def run_cross_examination(proposal_id: str) -> dict:
        """Run the cross-examination agent to pressure-test the gathered discovery before writing."""
        return client.post(f"/proposals/{proposal_id}/agents/cross-examine")

    @mcp.tool()
    def run_pain_chain(proposal_id: str) -> dict:
        """Run the pain-chain agent to map the client's problem chain (pain -> cause -> impact)."""
        return client.post(f"/proposals/{proposal_id}/agents/pain-chain")

    @mcp.tool()
    def write_proposal_from_input(
        proposal_id: str,
        input_text: str | None = None,
        target_monthly_budget: float | None = None,
        start_date: str | None = None,
        target_date: str | None = None,
        target_milestone: str | None = None,
        blackouts: list[dict] | None = None,
        weekly_hours: float | None = None,
        engagement_term: dict | None = None,
        short_bid: bool | None = None,
        target_budget: float | None = None,
        adversarial_constraints: str | None = None,
        pricing_method: str | None = None,
        billing_rate_override: float | None = None,
        force_llm: bool = False,
        allow_research_plan: bool = True,
        research_mode: str | None = None,
        hermes_profile: str | None = None,
        engagement_kind: str | None = None,
        planning_tier: str | None = None,
        planning_scope_override: dict | None = None,
        include_exhibits: bool = False,
        definition_snapshot_id: str | None = None,
    ) -> dict:
        """Generate a proposal draft directly from pasted notes (the fast path).

        Pass exactly one of input_text or definition_snapshot_id. definition_snapshot_id is the id of an
        immutable definition snapshot (POST /proposals/{id}/definition/snapshots) composed from the proposal's
        reviewed, selected sources, such as imported meeting recording transcripts; the writer then uses that
        snapshot text instead of pasted notes.

        target_monthly_budget is the monthly cap or upper budget band.
        start_date is the requested ISO start date.
        target_date is the client's ISO deadline.
        target_milestone is due by target_date (none means all milestones).
        blackouts are [{start, end, label: Freeze|Blackout}].
        weekly_hours is an explicit owner-set weekly pace.
        engagement_term is {initial_months, then: month_to_month|renew|end}.
        short_bid is true/false (None selects automatically).
        input_text is raw discovery notes / requirements / a transcript. It is saved and fed to the
        writer along with the attached campaign(s). target_budget caps pricing; adversarial_constraints
        are objections/budget signals applied as controlling facts. Set force_llm=true to require the
        LLM path (otherwise a deterministic fallback may be used). Returns a background write job (id, status), not the draft: poll get_write_job until completed or failed.
        billing_rate_override: the hourly rate of this draft. 0 means "do not show prices". It is not the same as no
        rate: send 0 only when the person says so themselves.
        engagement_kind=greenfield|brownfield|audit prices a fixed-price planning engagement from the planning
        catalog (pricing_method is forced to fixed_price; the draft contains no implementation price).
        planning_tier forces poc|sprint|program; planning_scope_override hands the counts in directly
        (see quote_planning_scope).
        hermes_profile names the Hermes gateway profile that writes the draft (default: the proposal_writer agent
        config's profile, proposal-writer). Hermes owns the model and reasoning settings; Proposer has no direct model provider.

        Once the job completes its run is the pre-review draft. Every new draft gets one automatic adversarial review
        and one master revision by the writer: poll get_review_status until terminal is true, then call
        get_latest_draft for the finalized draft. Do not edit the draft while the review is in progress.
        include_exhibits=true adds supporting tables (the milestone task breakdown plus tables built from facts in the input, never dollar amounts). With an MSA-2026 contract they print as Statement of Work schedules; otherwise as Appendices.
        """
        if (input_text is None) == (definition_snapshot_id is None):
            raise ToolError("Pass exactly one of input_text or definition_snapshot_id.")
        body = {
            **compact(input_text=input_text, definition_snapshot_id=definition_snapshot_id),
            **compact(
                target_monthly_budget=target_monthly_budget,
                start_date=start_date,
                target_date=target_date,
                target_milestone=target_milestone,
                blackouts=blackouts,
                weekly_hours=weekly_hours,
                engagement_term=engagement_term,
                short_bid=short_bid,
            ),
            **_writer_options(
                target_budget=target_budget,
                adversarial_constraints=adversarial_constraints,
                pricing_method=pricing_method,
                billing_rate_override=billing_rate_override,
                force_llm=force_llm,
                allow_research_plan=allow_research_plan,
                research_mode=research_mode,
                hermes_profile=hermes_profile,
                engagement_kind=engagement_kind,
                planning_tier=planning_tier,
                planning_scope_override=planning_scope_override,
                include_exhibits=include_exhibits,
            ),
        }
        return _queue_write(client, f"/proposals/{proposal_id}/agents/write-from-input", body)

    @mcp.tool()
    def write_proposal(
        proposal_id: str,
        target_budget: float | None = None,
        adversarial_constraints: str | None = None,
        pricing_method: str | None = None,
        billing_rate_override: float | None = None,
        force_llm: bool = False,
        allow_research_plan: bool = True,
        research_mode: str | None = None,
        hermes_profile: str | None = None,
        engagement_kind: str | None = None,
        planning_tier: str | None = None,
        planning_scope_override: dict | None = None,
        include_exhibits: bool = False,
    ) -> dict:
        """Generate a proposal draft from the proposal's stored Q&A (the guided path).

        Use this after the interview is complete (and optionally cross-examination / pain-chain).
        Returns a background write job (id, status): poll get_write_job until completed or failed.
        billing_rate_override: the hourly rate of this draft. 0 means "do not show prices". It is not the same as no
        rate: send 0 only when the person says so themselves.
        hermes_profile names the Hermes gateway profile that writes the draft (default: the proposal_writer agent
        config's profile, proposal-writer). Hermes owns the model and reasoning settings; Proposer has no direct model provider.
        The finished run is the pre-review draft: every new
        draft gets one automatic adversarial review and one master revision by the writer. Poll
        get_review_status until terminal is true, then call get_latest_draft for the finalized draft.
        Do not edit the draft while the review is in progress.
        include_exhibits=true adds supporting tables (the milestone task breakdown plus tables built from facts in the input, never dollar amounts). With an MSA-2026 contract they print as Statement of Work schedules; otherwise as Appendices.
        """
        body = _writer_options(
            target_budget=target_budget,
            adversarial_constraints=adversarial_constraints,
            pricing_method=pricing_method,
            billing_rate_override=billing_rate_override,
            force_llm=force_llm,
            allow_research_plan=allow_research_plan,
            research_mode=research_mode,
            hermes_profile=hermes_profile,
            engagement_kind=engagement_kind,
            planning_tier=planning_tier,
            planning_scope_override=planning_scope_override,
            include_exhibits=include_exhibits,
        )
        return _queue_write(client, f"/proposals/{proposal_id}/agents/write-proposal", body)

    @mcp.tool()
    def get_write_job(proposal_id: str, job_id: str) -> dict:
        """Return a background write job: {id, kind, status, agent_run_id, error, created_at, started_at, finished_at,
        held}.

        status is queued, running, completed or failed. Poll every 30-60 s after write_proposal /
        write_proposal_from_input; when it is completed, poll get_review_status, then get_latest_draft.
        A second write for the same proposal returns 409 while one is queued or running.
        If status is failed, report error to the owner, do not poll get_review_status, and submit the
        write again only after fixing the cause.
        If held is set, a model switch is pending; tell the owner, and do not resubmit (the queued
        write starts by itself once the switch is applied).
        """
        return client.get(f"/proposals/{proposal_id}/agents/write-jobs/{job_id}")

    @mcp.tool()
    def get_latest_draft(proposal_id: str) -> dict:
        """Return the most recent proposal-writer run (the current draft).

        While the automatic review is in progress this is still the pre-review draft. Once
        get_review_status is terminal it is the finalized draft: the writer's master revision when
        one was applied (revision_status applied), otherwise the reviewed draft itself. Later edits
        become the latest run in turn.
        """
        return client.get(f"/proposals/{proposal_id}/agents/runs/latest/proposal-writer")

    @mcp.tool()
    def list_agent_runs(proposal_id: str) -> list:
        """List all agent runs for a proposal (writer, edits, enrichment), newest first."""
        return client.get(f"/proposals/{proposal_id}/agents/runs")

    @mcp.tool()
    def update_draft(
        proposal_id: str,
        overview_objectives: str | None = None,
        issues_you_face: str | None = None,
        solutions_that_define_success: str | None = None,
        scope_limitations: list[str] | None = None,
        pricing: str | None = None,
        executive_summary: str | None = None,
        exhibits: list[dict] | None = None,
        milestone_scope: dict | None = None,
    ) -> dict:
        """Manually edit sections of the latest draft. Only provided sections change.

        scope_limitations is a list of strings; the other fields are prose. Saves a new edit run.
        Wait until get_review_status is terminal first: an edit made while the automatic review is in
        progress becomes the latest draft and stops the review before its master revision. Edits
        after the draft is finalized do not trigger another review. While an owner-answer pass is
        running (apply_review_answers) an edit returns 409: edit once the pass finishes.
        exhibits replaces the whole Exhibits list: each item is {title, intro, columns, rows, source}; no currency amounts,
        no |, < or > and no line breaks (intro included); 2-8 columns, at most 60 rows and 8 exhibits. An invalid list is rejected with 422 and nothing is
        saved. Send [] to remove all exhibits.
        milestone_scope: {milestone id: one or two sentences} for engine-priced proposals; amounts are never editable
        On engine-priced proposals a changed `pricing` returns 409 (pricing comes from the engine offer) and rejects the
        whole call, so leave pricing out when editing narrative.
        """
        body = compact(
            overview_objectives=overview_objectives,
            issues_you_face=issues_you_face,
            solutions_that_define_success=solutions_that_define_success,
            scope_limitations=scope_limitations,
            pricing=pricing,
            executive_summary=executive_summary,
            exhibits=exhibits,
            milestone_scope=milestone_scope,
        )
        return client.patch(f"/proposals/{proposal_id}/agents/draft", json=body)

    @mcp.tool()
    def update_gov_draft(
        proposal_id: str, sections: list[dict] | None = None, review_items: list[dict] | None = None, milestone_scope: dict | None = None
    ) -> dict:
        """Edit a saved Gov draft, preserving history. Send the full sections array from get_latest_draft.

        Pricing is computed and cannot be manually changed. milestone_scope is {milestone id: one or two
        sentences} for engine-priced proposals; amounts are never editable. Resolved review items need a resolution note.
        Like update_draft, wait until get_review_status is terminal; later edits do not trigger another review.
        While an owner-answer pass is running (apply_review_answers) an edit returns 409.
        """
        return client.patch(f"/proposals/{proposal_id}/agents/draft", json=compact(template_key="gov", sections=sections, review_items=review_items, milestone_scope=milestone_scope))

    @mcp.tool()
    def regenerate_section(proposal_id: str, section_key: str, instruction: str | None = None) -> dict:
        """Regenerate one draft section with the writer.

        section_key is one of: overview_objectives, issues_you_face,
        solutions_that_define_success, pricing, executive_summary. For Gov use the saved section id
        (e.g. technical_approach or price_cost). instruction optionally guides it.
        Like update_draft, wait until get_review_status is terminal; later regenerations do not trigger
        another review. While an owner-answer pass is running (apply_review_answers) regeneration
        returns 409: wait for the pass to finish.
        On engine-priced proposals regenerating pricing returns 409 (pricing comes from the engine offer) and rejects the
        whole call, so leave pricing out when editing narrative.
        """
        body = compact(section_key=section_key, instruction=instruction)
        return client.post(f"/proposals/{proposal_id}/agents/draft/regenerate-section", json=body, timeout=WRITE_TIMEOUT_SECONDS)
