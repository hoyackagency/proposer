"""Client (company) tools."""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from ..client import ProposerClient
from ._util import compact


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def list_clients(
        legal_fields: Literal["incomplete"] | None = None, q: str | None = None, limit: int = 25, offset: int = 0
    ) -> list:
        """List clients (companies), newest first, `limit` at a time (default 25, at most 200).

        q matches the company or legal name (case-insensitive). Fewer than `limit` rows back means the end of the
        list; otherwise call again with offset += limit.

        legal_fields="incomplete" returns only clients whose MSA details (entity type, state of formation, notice
        address) are still blank; their contracts print generic words until the owner fills them.
        """
        limit = max(1, min(int(limit), 200))
        return client.get(
            "/clients",
            params=compact(legal_fields=legal_fields, q=q) | {"limit": limit, "offset": max(0, int(offset))},
        )

    @mcp.tool()
    def get_client(client_id: str) -> dict:
        """Get one client by id."""
        return client.get(f"/clients/{client_id}")

    @mcp.tool()
    def create_client(
        company_name: str,
        contact_name: str | None = None,
        contact_email: str | None = None,
        contact_title: str | None = None,
        address: str | None = None,
        industry: str | None = None,
        website: str | None = None,
        location: str | None = None,
        known_context: str | None = None,
        billing_rate: float | None = None,
        legal_name: str | None = None,
        entity_type: str | None = None,
        formation_jurisdiction: str | None = None,
        source: str | None = None,
        source_id: str | None = None,
    ) -> dict:
        """Create a client. Only company_name is required.

        billing_rate is the client's blended hourly rate. Leave it out and the organization default rate applies.
        0 means "do not show prices". It is not the same as no rate: send 0 only when the person says so themselves.
        known_context is freeform background the proposal writer can use.
        source is where the deal came from (upwork, hubspot, campaign, referral, direct, other); source_id is the
        Upwork job number, HubSpot record id or campaign id.
        """
        body = compact(
            company_name=company_name,
            contact_name=contact_name,
            contact_email=contact_email,
            contact_title=contact_title,
            address=address,
            industry=industry,
            website=website,
            location=location,
            known_context=known_context,
            billing_rate=billing_rate,
            legal_name=legal_name,
            entity_type=entity_type,
            formation_jurisdiction=formation_jurisdiction,
            source=source,
            source_id=source_id,
        )
        return client.post("/clients", json=body)

    @mcp.tool()
    def update_client(
        client_id: str,
        company_name: str | None = None,
        contact_name: str | None = None,
        contact_email: str | None = None,
        contact_title: str | None = None,
        address: str | None = None,
        industry: str | None = None,
        website: str | None = None,
        location: str | None = None,
        known_context: str | None = None,
        billing_rate: float | None = None,
        legal_name: str | None = None,
        entity_type: str | None = None,
        formation_jurisdiction: str | None = None,
        source: str | None = None,
        source_id: str | None = None,
    ) -> dict:
        """Update fields on an existing client. Only provided fields change.

        billing_rate 0 means "do not show prices". It is not the same as no rate: send 0 only when the person says so
        themselves.
        Do not edit a client (including source/source_id) while one of its proposals is under review: the edit
        changes the review packet's digest and ends the panel with "changed during review".
        """
        body = compact(
            company_name=company_name,
            contact_name=contact_name,
            contact_email=contact_email,
            contact_title=contact_title,
            address=address,
            industry=industry,
            website=website,
            location=location,
            known_context=known_context,
            billing_rate=billing_rate,
            legal_name=legal_name,
            entity_type=entity_type,
            formation_jurisdiction=formation_jurisdiction,
            source=source,
            source_id=source_id,
        )
        return client.patch(f"/clients/{client_id}", json=body)

    @mcp.tool()
    def delete_client(client_id: UUID) -> dict:
        """Delete a client (company) and its stored logo. This cannot be undone.

        Refused (409) while any proposals exist for the client: delete them first with delete_proposal.
        """
        return client.delete(f"/clients/{str(client_id)}")
