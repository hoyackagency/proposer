"""Offerings: lines of business (a campaign of kind "offering" plus a validated profile)."""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient
from ._util import compact


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def list_offerings(include_inactive: bool = False) -> list:
        """List offerings (lines of business), active only by default.

        Each row has name, description and a profile: key, match_criteria (description, include_signals,
        exclude_signals, example_titles), planning, structure and review_gate_default. Callers use the key and
        match_criteria to decide which offering a job fits.
        """
        if include_inactive:
            return client.get("/offerings", params={"include_inactive": "true"})
        return client.get("/offerings")

    @mcp.tool()
    def get_offering(key: str) -> dict:
        """Get one offering by its key (for example "data_pipelines"), including its full profile."""
        return client.get(f"/offerings/{key}")

    @mcp.tool()
    def create_offering(
        name: str,
        profile: dict,
        description: str | None = None,
        philosophy: str | None = None,
        voice_and_tone: str | None = None,
        win_themes_json: str | None = None,
        target_client_profile: str | None = None,
        default_deliverables_json: str | None = None,
        default_exclusions_json: str | None = None,
        default_pricing_table_json: str | None = None,
        default_pricing_method: str | None = None,
        default_billing_rate: float | None = None,
        variant: str | None = None,
        is_active: bool | None = None,
        default_contract_ids: list[str] | None = None,
    ) -> dict:
        """Create an offering. profile is {key (lowercase, 2-64 chars, letters/digits/underscore), match_criteria,
        planning, structure, review_gate_default}; it is validated server side. A duplicate key returns 409.

        default_contract_ids: the contracts a new proposal of this offering includes, in order (ids from
        list_contracts). Omit it and the offering follows the workspace's "include on new proposals" contracts;
        [] means no contracts."""
        body = compact(
            name=name, description=description, philosophy=philosophy, voice_and_tone=voice_and_tone,
            win_themes_json=win_themes_json, target_client_profile=target_client_profile,
            default_deliverables_json=default_deliverables_json, default_exclusions_json=default_exclusions_json,
            default_pricing_table_json=default_pricing_table_json, default_pricing_method=default_pricing_method,
            default_billing_rate=default_billing_rate, variant=variant, is_active=is_active, profile=profile,
            default_contract_ids=default_contract_ids,
        )
        return client.post("/offerings", json=body)

    @mcp.tool()
    def update_offering(
        key: str,
        name: str | None = None,
        description: str | None = None,
        philosophy: str | None = None,
        voice_and_tone: str | None = None,
        win_themes_json: str | None = None,
        target_client_profile: str | None = None,
        default_deliverables_json: str | None = None,
        default_exclusions_json: str | None = None,
        default_pricing_table_json: str | None = None,
        default_pricing_method: str | None = None,
        default_billing_rate: float | None = None,
        variant: str | None = None,
        is_active: bool | None = None,
        profile: dict | None = None,
        default_contract_ids: list[str] | None = None,
        inherit_workspace_contracts: bool = False,
    ) -> dict:
        """Update an offering. Only provided fields change. profile, when given, replaces the whole profile and its
        key must match; set is_active=false to retire the offering. default_contract_ids replaces the contracts a new
        proposal of this offering includes, in order (ids from list_contracts; [] means none). Set
        inherit_workspace_contracts=true without a list to follow workspace defaults again."""
        body = compact(
            name=name, description=description, philosophy=philosophy, voice_and_tone=voice_and_tone,
            win_themes_json=win_themes_json, target_client_profile=target_client_profile,
            default_deliverables_json=default_deliverables_json, default_exclusions_json=default_exclusions_json,
            default_pricing_table_json=default_pricing_table_json, default_pricing_method=default_pricing_method,
            default_billing_rate=default_billing_rate, variant=variant, is_active=is_active, profile=profile,
            default_contract_ids=default_contract_ids,
        )
        if inherit_workspace_contracts:
            if default_contract_ids is not None:
                raise ValueError("Choose either workspace defaults or a list of contracts.")
            body["default_contract_ids"] = None
        return client.patch(f"/offerings/{key}", json=body)
