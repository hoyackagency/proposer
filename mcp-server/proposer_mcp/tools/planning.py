"""Planning-engagement pricing: the catalog and a stateless quote."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def get_planning_catalog() -> dict:
        """Return the planning pricing catalog: line items with AI-adjusted unit hours, groups, tiers, floors, rounding rules, ceiling, and version.

        Planning engagements (greenfield, brownfield, audit) are fixed price: Proposer sizes the scope as counts and prices them from this catalog.
        """
        return client.get("/pricing/planning/catalog")

    @mcp.tool()
    def quote_planning_scope(scope: dict, billing_rate: float) -> dict:
        """Price a planning scope without a proposal (dry run).

        scope is a PlanningScopeInputs object: engagement_kind (greenfield|brownfield|audit), optional tier (poc|sprint|program),
        functional_areas (>=1), has_ux, ux_views, prototype, external_integrations, research_items, compliance_or_nfr,
        repos_or_locations, approx_loc_k (thousands of lines), client_hard_specs, rationale. billing_rate is the approved hourly rate.
        Returns the PlanningPricingTable (line items, billed hours, fixed fee, tier, timeline, notes). Incoherent scopes fail with a 422.
        """
        return client.post("/pricing/planning/quote", json={"scope": scope, "billing_rate": billing_rate})
