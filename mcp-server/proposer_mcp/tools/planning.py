"""Planning-engagement pricing and versioned proposal planning documents."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..client import ProposerClient
from ..files import public_link
from ._util import compact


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

    @mcp.tool()
    def list_planning_templates() -> dict:
        """List ready-made and workspace planning templates, their document choices, and the document catalog.

        Choose a listed template key for update_planning_document_settings. Owners create templates in the app.
        """
        return client.get("/planning-templates")

    @mcp.tool()
    def get_planning_document_catalog(proposal_id: str) -> dict:
        """Return the proposal's saved planning settings, document kinds, dependency order and download formats.

        Retired documents remain available on old proposals and are not offered for new plans.

        Selecting a profile in this catalog does not change anything. Use update_planning_document_settings with
        apply_profile=true to replace selections, methodology and block cap deliberately.
        """
        return client.get(f"/proposals/{proposal_id}/planning-documents/catalog")

    @mcp.tool()
    def list_planning_documents(proposal_id: str) -> list:
        """List generated planning documents, their current structured content, versions, review state and source selection."""
        return client.get(f"/proposals/{proposal_id}/planning-documents")

    @mcp.tool()
    def update_planning_document_settings(
        proposal_id: str,
        profile: str | None = None,
        kinds: list[str] | None = None,
        methodology: str | None = None,
        max_block_hours: int | None = None,
        clear_max_block_hours: bool = False,
        apply_profile: bool = False,
    ) -> dict:
        """Update only the supplied planning settings, or explicitly apply a profile's complete defaults.

        profile is a planning template key from list_planning_templates, ready-made or the workspace's own.
        apply_profile=true deliberately replaces kinds,
        methodology and max_block_hours with that profile's defaults. Otherwise omitted fields are unchanged.
        methodology is sfp|story_points|bottom_up|mixed. Set clear_max_block_hours=true to remove the cap;
        max_block_hours=100 enables the 100-hour coherent-delivery-block cap.
        """
        if clear_max_block_hours and max_block_hours is not None:
            raise ToolError("Pass either max_block_hours or clear_max_block_hours, not both.")
        body = compact(profile=profile, kinds=kinds, methodology=methodology, max_block_hours=max_block_hours)
        body["apply_profile"] = apply_profile
        if clear_max_block_hours:
            body["max_block_hours"] = None
        return client.put(f"/proposals/{proposal_id}/planning-documents/settings", json=body)

    @mcp.tool()
    def generate_planning_documents(
        proposal_id: str,
        definition_snapshot_id: str,
        kinds: list[str],
        hermes_profile: str | None = None,
    ) -> dict:
        """Queue draft generation from one immutable definition snapshot; returns a background write job immediately.

        Poll the existing get_write_job(proposal_id, job_id) every 30-60 seconds until completed or failed.
        Successful kinds remain drafts if a later kind fails; inspect the linked agent run for per-kind failures.
        No proposal write or review starts automatically. Generated content needs review before it can become a
        selected proposal source. kinds uses the catalog's document kind values; jira_register also requires
        jira_plan in the same job because its content is derived deterministically from that plan.
        """
        body = compact(
            definition_snapshot_id=definition_snapshot_id,
            kinds=kinds,
            hermes_profile=hermes_profile,
        )
        job = client.post(
            f"/proposals/{proposal_id}/planning-documents/generate",
            params={"background": "true"},
            json=body,
        )
        hint = (
            "Poll get_write_job every 30-60 s until completed or failed. Generated versions are drafts; "
            "read and review each exact version before including it as a proposal source."
        )
        return {**job, "next": hint} if isinstance(job, dict) else job

    @mcp.tool()
    def get_planning_document(proposal_id: str, document_id: str) -> dict:
        """Read one planning document's current structured JSON and complete version/review/source metadata."""
        return client.get(f"/proposals/{proposal_id}/planning-documents/{document_id}")

    @mcp.tool()
    def edit_planning_document(
        proposal_id: str,
        document_id: str,
        content: dict,
        expected_version: int | None = None,
    ) -> dict:
        """Validate structured JSON and save it as a new agent-channel draft, preserving the old version.

        expected_version optionally refuses an edit if the document changed since it was read. The edit archives
        previous proposal sources; the new draft needs review before it can be included. Existing definition
        snapshots remain immutable.
        """
        body = compact(content=content, expected_version=expected_version)
        body["channel"] = "agent"
        return client.put(f"/proposals/{proposal_id}/planning-documents/{document_id}", json=body)

    @mcp.tool()
    def review_planning_document(proposal_id: str, document_id: str) -> dict:
        """Review the current exact version in the visible agent channel and create its proposal source.

        This records an agent review, not owner approval. Generated content needs review; do not describe an agent
        review as owner acceptance. If the document is enabled, the reviewed source is selected. A later edit creates
        a new draft and archives this source.
        """
        return client.post(
            f"/proposals/{proposal_id}/planning-documents/{document_id}/review",
            json={"channel": "agent"},
        )

    @mcp.tool()
    def set_planning_document_selection(proposal_id: str, document_id: str, selected: bool) -> dict:
        """Include or exclude the current reviewed planning-document source without changing its content or settings.

        Selection requires the current version to be reviewed. Deselection preserves its source for later reselection.
        """
        return client.post(
            f"/proposals/{proposal_id}/planning-documents/{document_id}/selection",
            json={"selected": selected},
        )

    @mcp.tool()
    def download_planning_document(proposal_id: str, document_id: str, format: str = "markdown") -> dict:
        """Return the current version rendered as markdown|json|yaml|svg|csv, plus its direct download URL.

        Markdown and JSON are available for every kind; OpenAPI adds yaml, database adds svg, and Jira kinds add csv.
        Every format is rendered from the same structured content. JSON content is returned as parsed JSON; other
        formats are returned as text. Nothing is written to the local filesystem by this tool.
        """
        fmt = format.lower().strip()
        if fmt not in {"markdown", "json", "yaml", "svg", "csv"}:
            raise ToolError("format must be markdown, json, yaml, svg or csv")
        path = f"/proposals/{proposal_id}/planning-documents/{document_id}/download"
        content = client.get(path, params={"format": fmt})
        return {"format": fmt, "content": content, "url": public_link(client, path, f"?format={fmt}")}
