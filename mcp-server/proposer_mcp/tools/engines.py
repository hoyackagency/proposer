# mcp-server/proposer_mcp/tools/engines.py
"""Engine runs (WS3a): estimate and price a proposal from requirements and identification runs."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def run_engines(proposal_id: str, inputs: dict) -> dict:
        """Estimate and price a proposal with Proposer's engines; stores an immutable run and returns it.

        inputs = {
          "requirements": [{"requirement": {"r_id": "R-001", "provenance": "client_stated"|"derived"|"optional",
                            "withdrawn": false, "flags": {"derived","undocumented_external","no_acceptance_criterion",
                            "new_technology"}, "premium": false}, "title": "...", "depends_on": ["R-000"]}],
          "runs": [FunctionList, FunctionList, FunctionList],            # exactly three independent identification runs
          "baseline_id": null | "<id of a frozen estimate baseline>",   # optional; binds the run to the baseline: its
                                                                        # requirements must match, quotes get locators
          "classifications": [[ItemClassification...], [...], [...]],   # one list per run, every item_id classified
          "adopt": "majority" | {"run": 1|2|3, "reason": "why the majority list is not used"},
          "maturity": {"state": "ic"|"apd"|"rc"|"rc_on_signature"|"uid", "evidence": "...", "sources": ["..."]},
          "estimate": {"development_type": "new_development"|"enhancement", "activities_excluded": [],
                       "include_optional": [], "strike": [],
                       "milestone_plan": null | [                     # optional owner milestones
                         {"label": "...", "note": "...",
                          "lines": [{"r_ids": ["R-015"] | "rest", "activities": "all" | ["plan", "specify", "design"]}]},
                         {"rule": true, "activities": ["build", "test", "implement"]}]},
          "capacity": {"start_date": "YYYY-MM-DD", "paces": [30, 34], "resources_min": 1, "resources_max": 6,
                       "commitment": "term"|"none", "payment_terms": "standard", "holidays": [], "target_date": null,
                       "role_availability": null | {"senior": 20}},   # optional hours per week by role (packages only)
          # Optional mixed-method path (work packages). Without "packages" the run is a legacy run:
          "packages": [{"package_id": "WP-001", "title": "...", "package_class": "functional"|"delivery"|"nfr"|...,
                        "method": "sfp_parametric"|"bottom_up"|"analogy"|"expert_judgment", "rationale": "...",
                        "alternatives_rejected": [{"method": "analogy", "reason": "..."}],   # required
                        "covers": ["delivery.ci_cd"], "r_ids": ["R-001"], ...method fields (lines, comparables or
                        judgment)}],           # at most one sfp_parametric package; every in-scope R-id needs an owner
          "exclusions": [{"coverage_key": "...", "r_ids": [], "responsibility": "client"|"third_party"|
                          "out_of_scope"|"not_applicable", "reason": "..."}],
          "costs": {"external": [{"label": "...", "amount": "125", "basis": {...}}], "allowances": [...]},
          "estimate.lane": "software_implementation" | "modernization_integration",  # inside "estimate"; non-default
                                                                        # lanes need packages
          # Optional Phase 3 fields; every one requires packages and opts into archived AI/risk/compute catalogs:
          "ai": null | {"applications": [{
              "assumption_id": "hypothesis.2x",                    # read list_ai_assumptions for IDs and limitations
              "parameter_type": null | "throughput_multiplier" | "time_ratio",  # override requires effect too
              "effect": null | "positive decimal",                 # override evidence is judgment, not measured savings
              "targets": [{"package_id": "WP-001", "coverage_key": "functional.build", "r_id": "R-001"}],
              "transfer_rationale": "why this source and metric transfer to these exact activities",
              "applicability": {"status": "unreviewed"|"reviewed_scenario"|"approved_for_offer",
                                "rationale": "...", "reviewer": null | "owner-supplied label"},
              "incremental_evidence": null | "separate comparative evidence when the benchmark already includes AI",
              "oversight": [                                      # all three keys exactly once, no double counting
                {"key": "ai_oversight.orchestration", "disposition": "source_included"|"package"|"not_applicable",
                 "package_id": null | "WP-003", "reason": "..."},
                {"key": "ai_oversight.review", ...}, {"key": "ai_oversight.rework", ...}]
          }]},
          "risk_model": null | {
              "trials": null | 10000, "seed": null | 0,           # policy default 10000; divisible by 10; max 50000
              "packages": [{"package_id": "WP-001", "distribution": "point_mass"|"split_lognormal",
                            "p50": "1", "p10": null | "0.8", "p90": null | "1.3", "rationale": null | "...",
                            "basis": {"status": "measured"|"published"|"inferred"|"judgment", "note": "..."},
                            "driver_id": null | "shared.1", "loading": "-1..1"}],
              "drivers": [{"driver_id": "shared.1", "title": "..."}],
              "events": [{"risk_id": "RSK-001", "title": "...", "driver": "...", "owner": "...",
                          "probability": "0..1", "low_hours": "0", "mode_hours": "5", "high_hours": "12",
                          "treatment": "...", "allocations": [{"package_id": "WP-001", "share": "1"}],
                          "impact_basis": {"status": "judgment", "note": "..."},
                          "overlap": "included_baseline"|"separate"|"unknown"}],
              "allowances": [{"hours": "5", "allocations": [{"package_id": "WP-001", "share": "1"}],
                              "basis": {"status": "judgment", "note": "..."}, "risk_ids": []}]
          },
          "compute": [{"purpose": "proposal"|"implementation"|"operation",  # each purpose at most once
                       "usage": [{"usage_id": "tokens.input", "kind": "input_tokens"|"output_tokens"|
                                  "cached_input_tokens"|"calls"|"retries"|"tool_calls"|"gpu_runtime"|"storage"|"egress",
                                  "quantity": null | "non-negative decimal", "unit": "million_tokens",
                                  "price_id": null | "catalog price ID", "basis": null | "required when quantity unknown"}],
                       "allowance": null | "non-negative decimal"}],
          "quote_policy": null | {"version": "quote.v1", "percentile": 50|70|80},  # default 70
          # Never send "scenario": it is service-stamped only by create_estimate_comparison.
        }
        A bottom_up line's coverage_key must be one of its package's covers. With packages, a duplicate coverage claim,
        an unowned requirement, a package R-id that is struck, withdrawn or an optional not included, or an SFP R-id
        with no identified functions stops the run needs_review; a coverage gap
        or a judgment-only package is a warn finding (get_engine_run_findings). Never send labor_cost: the server
        stamps it from the company profile.
        AI targets are non-overlapping SFP functional.specify/design/build activities with r_id, or bottom-up coverage
        lines without r_id. Throughput divides eligible hours by the multiplier; time_ratio multiplies them. Unknown
        benchmark AI inclusion, unapproved applicability and output-volume transfer without offer approval remain
        scenario_only. An included benchmark needs separate incremental_evidence. source_included oversight must be
        inside the catalog measurement
        boundary; package oversight names the one owning package; invalid or duplicate oversight stops calculation.
        Never claim approved_for_offer or invent a reviewer from your own judgment: use that status only when owner
        explicitly instructs you and supplies the rationale. Scenario-only capacity rows need set_engine_offer's
        exception_reason; send that only on explicit owner instruction, quoting the owner's reason word for word.
        Risk packages must each declare uncertainty; allocation shares sum to 1. One shared event is sampled once, never
        once per package. An event plus an allowance covering its risk_id is duplicate contingency and stops the run;
        unknown overlap and failed convergence warn and remain scenario_only. Percentiles are modeled, not measured
        coverage or guarantees. Compute prices come from list_compute_price_catalog; unknown quantity, unit or price is
        not_calculated, never zero. Only implementation compute affects internal delivery cost. Compute, internal price
        catalogs, labor, cost, margin, markup and comparison cost deltas are never client-safe.
        Upwork-safe, the fee gross-up, the rate floor and the advance % are taken from the proposal and company
        profile, never from inputs. status is complete, gate_failed or needs_review (reason says why; fix the inputs
        and run again: runs are immutable). Then adopt_engine_run and set_engine_offer; documents read only the
        client view. Never quote internal figures (utilization, engine unit, floor, gross-up) to a client.
        A milestone plan carves milestones by requirement and activity: named lines claim first, "rest" lines then take
        what is left of their activities, and a rule entry (at most one rule entry per plan) groups the remainder with
        the engine's size rule (it expands in place). Every priced (requirement, activity) pair must land exactly once,
        or the run is needs_review.
        A label (up to 80 characters) and a note (up to 300) are plain words: never put money, percentages or hours in
        them. Both reach the client: the note is printed after the milestone's scope in the price table, so write it as
        a condition for the client (for example "Purchased only after a go decision.")."""
        return client.post(f"/proposals/{proposal_id}/engine-runs", json=inputs)

    @mcp.tool()
    def list_engine_runs(proposal_id: str) -> list:
        """List a proposal's engine runs: id, status, reason, P70 hours, adopted."""
        return client.get(f"/proposals/{proposal_id}/engine-runs")

    @mcp.tool()
    def get_engine_run(proposal_id: str, run_id: str) -> dict:
        """One engine run with its inputs and every stage block (including the owner-only internal block)."""
        return client.get(f"/proposals/{proposal_id}/engine-runs/{run_id}")

    @mcp.tool()
    def adopt_engine_run(proposal_id: str, run_id: str) -> dict:
        """Make a complete run the proposal's adopted run (un-adopts the previous one and clears a stale offer).
        Returns 409 while an automatic review or draft is in progress."""
        return client.post(f"/proposals/{proposal_id}/engine-runs/{run_id}/adopt")

    @mcp.tool()
    def get_engine_client_view(proposal_id: str, run_id: str) -> dict:
        """The client-safe numbers of a run: hours P50/P70/P80, milestones, critical path, capacity menu with
        unit, fee, weeks, end dates and invoices. Safe to use in client text."""
        return client.get(f"/proposals/{proposal_id}/engine-runs/{run_id}/client-view")

    @mcp.tool()
    def set_engine_offer(proposal_id: str, run_id: str, row_id: str, exception_reason: str | None = None) -> dict:
        """Pick the capacity row (for example "R3@30") of the adopted run that the proposal offers.
        A row marked as needing owner review is refused (409) unless exception_reason is sent. Send exception_reason
        ONLY when the owner explicitly instructed you to offer that row, and quote the owner's reason word for word;
        never write one yourself. An exception sent over MCP is recorded as agent-entered and shows the warning
        finding exception_by_agent until the owner confirms it. A run whose stored payload or calculation trace was
        altered can never be offered.
        Returns 409 while an automatic review or draft is in progress."""
        body = {"run_id": run_id, "row_id": row_id}
        if exception_reason is not None:
            body["exception_reason"] = exception_reason
        return client.put(f"/proposals/{proposal_id}/engine-offer", json=body)

    @mcp.tool()
    def clear_engine_offer(proposal_id: str) -> dict:
        """Clear the proposal's engine offer (the adopted run stays adopted). Documents then use the draft's own
        pricing, and a draft that was written from an offer blocks export (engine_stale) until an offer is chosen
        again or the draft is regenerated.
        Returns 409 while an automatic review or draft is in progress."""
        return client.delete(f"/proposals/{proposal_id}/engine-offer")

    @mcp.tool()
    def get_engine_offer_status(proposal_id: str) -> dict:
        """The proposal's engine offer, why it is stale (stale_reason, null when usable) and its milestones
        (id, titles; also the plan's label and note when the run has a milestone plan). Check before writing or
        exporting; a stale offer blocks export.
        Also returns `applies` (whether the offer prices this proposal) and `draft_run_mismatch` (prose written for an
        earlier engine run). `hours_allowance` (the hours the price adds for the unexpected) is for the firm only: never
        repeat it to the buyer."""
        return client.get(f"/proposals/{proposal_id}/engine-offer")
