# mcp-server/proposer_mcp/tools/estimation.py
"""Defensible estimation: baselines, calculation traces, verify, replay, findings, independent checks and the audit trail."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def create_estimate_baseline(proposal_id: str, baseline: dict) -> dict:
        """Create a working estimate baseline: what is being estimated, frozen later so runs can bind to it.

        baseline = {"purpose": "indicative"|"budget"|"commitment", "maturity": "ic"|"apd"|"rc"|"rc_on_signature"|"uid",
                    "validity_conditions": "...", "owner": "...", "boundary": "...", "exclusions": ["..."],
                    "currency": "USD", "definition_snapshot_id": "<definition snapshot id>",
                    "requirements": [the same requirement entries run_engines takes]}
        Returns the baseline with preview_sha256, the hash freeze_estimate_baseline needs."""
        return client.post(f"/proposals/{proposal_id}/estimate-baselines", json=baseline)

    @mcp.tool()
    def list_estimate_baselines(proposal_id: str) -> list:
        """A proposal's estimate baselines, oldest revision first (status working, reviewed, frozen or superseded)."""
        return client.get(f"/proposals/{proposal_id}/estimate-baselines")

    @mcp.tool()
    def get_estimate_baseline(proposal_id: str, baseline_id: str) -> dict:
        """One estimate baseline with its requirements, version and preview_sha256."""
        return client.get(f"/proposals/{proposal_id}/estimate-baselines/{baseline_id}")

    @mcp.tool()
    def review_estimate_baseline(proposal_id: str, baseline_id: str, expected_version: int) -> dict:
        """Mark a working baseline reviewed. expected_version is the baseline's current version; a stale one is a 409
        that names the current version."""
        return client.post(f"/proposals/{proposal_id}/estimate-baselines/{baseline_id}/review",
                           json={"expected_version": expected_version})

    @mcp.tool()
    def freeze_estimate_baseline(proposal_id: str, baseline_id: str, expected_sha256: str) -> dict:
        """Freeze a working or reviewed baseline (immutable afterwards). expected_sha256 is its preview_sha256; a
        stale one is a 409 that names the current hash."""
        return client.post(f"/proposals/{proposal_id}/estimate-baselines/{baseline_id}/freeze",
                           json={"expected_sha256": expected_sha256})

    @mcp.tool()
    def supersede_estimate_baseline(proposal_id: str, baseline_id: str, baseline: dict) -> dict:
        """Replace a frozen baseline with a new working revision (same body as create_estimate_baseline)."""
        return client.post(f"/proposals/{proposal_id}/estimate-baselines/{baseline_id}/supersede", json=baseline)

    @mcp.tool()
    def explain_engine_calculation(proposal_id: str, run_id: str, node_id: str | None = None, offset: int = 0,
                                   limit: int = 200) -> dict:
        """The calculation trace of an engine run: one node per arithmetic step with its formula, inputs, output,
        evidence status and reconciliation against the run outputs. Pass node_id to drill into one node (the answer
        adds its children, the nodes that use it). limit is at most 1000. A run from before traces were recorded
        returns trace_status "not_recorded" and no nodes."""
        params: dict = {"offset": offset, "limit": limit}
        if node_id is not None:
            params["node_id"] = node_id
        return client.get(f"/proposals/{proposal_id}/engine-runs/{run_id}/calculations", params=params)

    @mcp.tool()
    def verify_engine_run(proposal_id: str, run_id: str) -> dict:
        """Check a run's stored inputs and outputs against their hashes: intact, altered or legacy_unhashed."""
        return client.get(f"/proposals/{proposal_id}/engine-runs/{run_id}/verify")

    @mcp.tool()
    def replay_engine_run(proposal_id: str, run_id: str) -> dict:
        """Re-run the engines over the run's own stamped inputs and archived constants, and compare with the stored
        outputs: reproduced, differs (with the differing paths) or not_replayable (with the reason). Writes nothing."""
        return client.post(f"/proposals/{proposal_id}/engine-runs/{run_id}/replay")

    @mcp.tool()
    def list_estimate_audit(proposal_id: str, entity: str | None = None, limit: int = 100) -> list:
        """The estimation audit trail, newest first. entity filters (baseline, run, offer); limit is at most 1000."""
        params: dict = {"limit": limit}
        if entity is not None:
            params["entity"] = entity
        return client.get(f"/proposals/{proposal_id}/estimate-audit", params=params)

    @mcp.tool()
    def get_engine_run_findings(proposal_id: str, run_id: str) -> dict:
        """The evidence findings of any engine run (not only the offered one): {"run_id", "offered", "findings":
        [{"code", "severity": "block"|"warn"|"info", "message", "ids"}]}. Covers integrity, constants, coverage gaps and
        overlaps, judgment-only packages, unreviewed analogy actuals, missing or divergent independent checks and
        labor cost not calculated. Only block findings stop an offer; warn findings are shown, not enforced yet."""
        return client.get(f"/proposals/{proposal_id}/engine-runs/{run_id}/findings")

    @mcp.tool()
    def record_independent_check(proposal_id: str, run_id: str, check: dict) -> dict:
        """Record an independent check of a complete run: a separately authored work package whose total hours are
        compared with the run's P50. check = {"method": "bottom_up"|"analogy"|"expert_judgment", "author": "...",
        "authored_independently": true|false, "shared_inputs": ["requirements_baseline"|"function_list"|
        "classifications"|"primary_estimate"|"benchmark"], "package": <a work package of the same method, as in
        run_engines>}. The check is independent only when authored independently and nothing but the requirements
        baseline was shared; otherwise it is recorded as dependent. Returns the check with its divergence from the
        primary P50 and its state (within_threshold or divergent_unreconciled). A check recorded over MCP is flagged
        (check_recorded_by_agent): its independence is self-attested. Record one only on an explicit owner instruction."""
        return client.post(f"/proposals/{proposal_id}/engine-runs/{run_id}/checks", json=check)

    @mcp.tool()
    def list_independent_checks(proposal_id: str, run_id: str) -> list:
        """A run's independent checks, newest first, each with independence, divergence, threshold, state
        (within_threshold, divergent_unreconciled or reconciled) and its reconciliations."""
        return client.get(f"/proposals/{proposal_id}/engine-runs/{run_id}/checks")

    @mcp.tool()
    def reconcile_independent_check(proposal_id: str, check_id: str, explanation: str, action: str) -> dict:
        """Record the reconciliation of a divergent check. action is accept_primary, revise_primary or
        accept_check_conditional. explanation is plain words (up to 1000 characters, no money, percentages or hours).
        A check within its threshold has nothing to reconcile (409). A reconciliation made over MCP is flagged
        (check_reconciled_by_agent) as not confirmed by the owner: send it only on an explicit owner instruction."""
        return client.post(f"/proposals/{proposal_id}/estimate-checks/{check_id}/reconcile",
                           json={"explanation": explanation, "action": action})
