"""Agent-config tools.

Agent configs are reusable settings for the app's agents (e.g. the proposal writer): the Hermes profile that writes,
default weekly hours, pricing-table columns, tone guidance, etc. The active config for an
agent_key feeds the writer. Settings are stored as a JSON object; these tools accept a native dict.
"""

from __future__ import annotations

import json
from typing import Any

from ..client import ProposerClient
from ._util import compact


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def list_agent_configs() -> list:
        """List all agent configurations (e.g. the proposal writer's Hermes profile and pricing settings)."""
        return client.get("/agent-configs")

    @mcp.tool()
    def create_agent_config(
        name: str,
        agent_key: str,
        description: str | None = None,
        settings: dict | None = None,
        is_active: bool = True,
    ) -> dict:
        """Create an agent config.

        agent_key identifies the agent (e.g. "proposal_writer"). settings is an object such as
        {"hermes_profile": "proposal-writer", "default_weekly_hours": 15,
         "executive_summary_tone": "grateful, confident, benefit-led"}.
        Proposer has no direct model provider; hermes_profile names the gateway profile that writes.
        """
        body = compact(
            name=name,
            agent_key=agent_key,
            description=description,
            settings_json=json.dumps(settings) if settings is not None else None,
            is_active=is_active,
        )
        return client.post("/agent-configs", json=body)

    @mcp.tool()
    def update_agent_config(
        config_id: str,
        name: str | None = None,
        description: str | None = None,
        settings: dict | None = None,
        is_active: bool | None = None,
    ) -> dict:
        """Update an agent config. Only provided fields change. settings replaces the settings object."""
        body = compact(
            name=name,
            description=description,
            settings_json=json.dumps(settings) if settings is not None else None,
            is_active=is_active,
        )
        return client.patch(f"/agent-configs/{config_id}", json=body)
