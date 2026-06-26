"""Campaign tools (full CRUD).

A campaign is a reusable proposal blueprint: voice & tone, win themes, target client profile,
default deliverables/exclusions, a default pricing table, tool stack, and workflow hour
assumptions. The proposal writer applies the attached campaign(s) when drafting.

The REST API stores list/object fields as JSON strings (``*_json``). These tools accept native
lists/dicts and serialize them, so callers never hand-write JSON.
"""

from __future__ import annotations

import json
from typing import Any

from ..client import ProposerClient
from ._util import compact


def _serialize(
    *,
    tools: list[str] | None,
    win_themes: list[str] | None,
    default_deliverables: list[str] | None,
    default_exclusions: list[str] | None,
    default_pricing_table: list[dict] | None,
    workflow_schema: dict | None,
    pricing_schema: dict | None,
) -> dict[str, Any]:
    """Map native campaign fields to the API's JSON-string columns (omitting unset ones)."""
    return compact(
        tools_json=json.dumps(tools) if tools is not None else None,
        win_themes_json=json.dumps(win_themes) if win_themes is not None else None,
        default_deliverables_json=json.dumps(default_deliverables) if default_deliverables is not None else None,
        default_exclusions_json=json.dumps(default_exclusions) if default_exclusions is not None else None,
        default_pricing_table_json=json.dumps(default_pricing_table) if default_pricing_table is not None else None,
        workflow_schema_json=json.dumps(workflow_schema) if workflow_schema is not None else None,
        pricing_schema_json=json.dumps(pricing_schema) if pricing_schema is not None else None,
    )


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def list_campaigns() -> list:
        """List all campaigns (proposal blueprints), ordered by name."""
        return client.get("/campaigns")

    @mcp.tool()
    def get_campaign(campaign_id: str) -> dict:
        """Get one campaign by id, including its tools, workflow, and pricing schemas."""
        return client.get(f"/campaigns/{campaign_id}")

    @mcp.tool()
    def create_campaign(
        name: str,
        description: str | None = None,
        philosophy: str | None = None,
        voice_and_tone: str | None = None,
        target_client_profile: str | None = None,
        win_themes: list[str] | None = None,
        tools: list[str] | None = None,
        default_deliverables: list[str] | None = None,
        default_exclusions: list[str] | None = None,
        default_pricing_table: list[dict] | None = None,
        workflow_schema: dict | None = None,
        pricing_schema: dict | None = None,
        default_pricing_method: str = "auto",
        default_billing_rate: float = 125,
        is_active: bool = True,
    ) -> dict:
        """Create a campaign.

        voice_and_tone shapes the writing; win_themes are value points to emphasize;
        target_client_profile describes who it's for; default_deliverables/exclusions seed scope.
        default_pricing_table is a list of rows like
        {"milestone": str, "scope": str, "hours": number, "estimate": number, "notes": str}.
        workflow_schema is hour assumptions, e.g. {"skill_build_hours_each": 8}.
        pricing_schema may hold {"default_weekly_hours": 15, "client_facing_columns": [...]}.
        """
        body = compact(
            name=name,
            description=description,
            philosophy=philosophy,
            voice_and_tone=voice_and_tone,
            target_client_profile=target_client_profile,
            default_pricing_method=default_pricing_method,
            default_billing_rate=default_billing_rate,
            is_active=is_active,
        )
        body.update(
            _serialize(
                tools=tools,
                win_themes=win_themes,
                default_deliverables=default_deliverables,
                default_exclusions=default_exclusions,
                default_pricing_table=default_pricing_table,
                workflow_schema=workflow_schema,
                pricing_schema=pricing_schema,
            )
        )
        return client.post("/campaigns", json=body)

    @mcp.tool()
    def update_campaign(
        campaign_id: str,
        name: str | None = None,
        description: str | None = None,
        philosophy: str | None = None,
        voice_and_tone: str | None = None,
        target_client_profile: str | None = None,
        win_themes: list[str] | None = None,
        tools: list[str] | None = None,
        default_deliverables: list[str] | None = None,
        default_exclusions: list[str] | None = None,
        default_pricing_table: list[dict] | None = None,
        workflow_schema: dict | None = None,
        pricing_schema: dict | None = None,
        default_pricing_method: str | None = None,
        default_billing_rate: float | None = None,
        is_active: bool | None = None,
    ) -> dict:
        """Update a campaign. Only provided fields change. Set is_active=false to archive it."""
        body = compact(
            name=name,
            description=description,
            philosophy=philosophy,
            voice_and_tone=voice_and_tone,
            target_client_profile=target_client_profile,
            default_pricing_method=default_pricing_method,
            default_billing_rate=default_billing_rate,
            is_active=is_active,
        )
        body.update(
            _serialize(
                tools=tools,
                win_themes=win_themes,
                default_deliverables=default_deliverables,
                default_exclusions=default_exclusions,
                default_pricing_table=default_pricing_table,
                workflow_schema=workflow_schema,
                pricing_schema=pricing_schema,
            )
        )
        return client.patch(f"/campaigns/{campaign_id}", json=body)

    @mcp.tool()
    def delete_campaign(campaign_id: str) -> dict:
        """Delete a campaign. Fails if any proposal still references it (deactivate it instead)."""
        return client.delete(f"/campaigns/{campaign_id}")
