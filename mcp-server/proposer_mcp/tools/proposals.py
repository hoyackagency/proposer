"""Proposal CRUD tools."""

from __future__ import annotations

import json
from typing import Any, Literal
from uuid import UUID

from mcp.server.mcpserver.exceptions import ToolError

from ..client import ProposerClient
from ._util import compact

# The names PATCH /proposals/{id}/shows takes (app.schemas.shows.Graph).
Graph = Literal["cone", "cone_added", "cone_published", "timeline", "payments", "team_sizes", "points", "price_split",
                "results", "risks", "gates", "ai", "advisory"]


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def list_proposals(
        client_id: str | None = None, q: str | None = None, limit: int = 25, offset: int = 0
    ) -> list:
        """List proposals, newest first, `limit` at a time (default 25, at most 200).

        client_id narrows to one client's proposals; q matches the title, project name or client name (case-insensitive).
        Fewer than `limit` rows back means the end of the list; otherwise call again with offset += limit."""
        limit = max(1, min(int(limit), 200))
        return client.get(
            "/proposals",
            params=compact(client_id=client_id, q=q) | {"limit": limit, "offset": max(0, int(offset))},
        )

    @mcp.tool()
    def get_proposal(proposal_id: str) -> dict:
        """Get full proposal detail: settings, Q&A records, cross-examination, pain-chain,
        pricing, generated documents, and resolved campaigns."""
        return client.get(f"/proposals/{proposal_id}")

    @mcp.tool()
    def create_proposal(
        client_id: str,
        title: str,
        project_name: str | None = None,
        campaign_ids: list[str] | None = None,
        pricing_method: str | None = None,
        msa_template: str | None = None,
        billing_rate_override: float | None = None,
        upwork_safe: bool | None = None,
        hide_scope_limitations: bool | None = None,
        notes: str | None = None,
        input_mode: str = "interactive",
        proposal_template: str | None = None,
        bid_context: dict | None = None,
        gov_attach_msa: bool = False,
        offering_key: str | None = None,
        review_gate: bool | None = None,
        scope: str | None = None,
        contract_ids: list[str] | None = None,
    ) -> dict:
        """Create a proposal for a client.

        scope: the scope of work (what the client needs, the deliverables and any constraints), up to 100,000
        characters. It is stored as the proposal's "Scope of work" source, which the writer reads from the first
        draft on. Prefer it over notes for describing the work; blank means no scope.

        offering_key: bind the proposal to an offering (a line of business, see list_offerings): its planning
        settings apply to the fields you do not send, and it is attached to the proposal. Unknown or inactive keys
        are refused. review_gate overrides the offering's review gate (omit to follow the offering default).

        campaign_ids: ids of campaigns to attach (their voice, themes, deliverables, and pricing
        assumptions drive the writer). pricing_method: auto, t_and_m, fixed_price, value_pricing,
        subscription, or license. msa_template: a filename from list_msa_templates, or none.
        Omit pricing_method and it stays auto: the writer then uses an attached campaign's or the offering's method,
        else the organization's default pricing method. Omit msa_template and the organization's default MSA applies;
        send "none" for no MSA.
        billing_rate_override: the hourly rate of this proposal. Leave it out and the client's rate applies, else the
        organization's. 0 means "do not show prices". It is not the same as no rate: send 0 only when the person says
        so themselves.
        proposal_template: default or gov. Gov is usable for public or private bids. Omit upwork_safe,
        hide_scope_limitations and proposal_template to use the organization's defaults.
        bid_context supplies optional buyer instructions, requirements, and verified experience.
        gov_attach_msa explicitly includes the selected MSA in new Gov drafts.
        upwork_safe masks your contact details in exports.
        hide_scope_limitations omits the Scope Limitations section and its table-of-contents
        entry from exports and previews; the draft keeps its scope limitations either way.

        contract_ids: the contracts this proposal includes, in the order they print (ids from list_contracts; any
        number up to 20). Omit it and the offering's default contracts apply, else the workspace's contracts marked
        "include on new proposals". msa_template still works: it names one contract by its file name.
        """
        body = compact(
            client_id=client_id,
            title=title,
            project_name=project_name,
            campaign_ids_json=json.dumps(campaign_ids) if campaign_ids is not None else None,
            pricing_method=pricing_method,
            msa_template=msa_template,
            billing_rate_override=billing_rate_override,
            upwork_safe=upwork_safe,
            hide_scope_limitations=hide_scope_limitations,
            proposal_template=proposal_template,
            bid_context=bid_context,
            gov_attach_msa=gov_attach_msa,
            notes=notes,
            input_mode=input_mode,
            offering_key=offering_key,
            review_gate=review_gate,
            scope=scope,
            contract_ids=contract_ids,
        )
        return client.post("/proposals", json=body)

    @mcp.tool()
    def update_proposal(
        proposal_id: str,
        title: str | None = None,
        project_name: str | None = None,
        status: str | None = None,
        notes: str | None = None,
        msa_template: str | None = None,
        campaign_ids: list[str] | None = None,
        pricing_method: str | None = None,
        billing_rate_override: float | None = None,
        upwork_safe: bool | None = None,
        include_charts: bool | None = None,
        include_glance: bool | None = None,
        include_visuals: bool | None = None,
        hide_scope_limitations: bool | None = None,
        proposal_template: str | None = None,
        bid_context: dict | None = None,
        gov_attach_msa: bool | None = None,
        msa_fields: dict | None = None,
        support_annual_percent: float | None = None,
        payment_terms: dict | None = None,
        experience: dict | None = None,
        offering_key: str | None = None,
        review_gate: bool | None = None,
        contract_ids: list[str] | None = None,
        validity: dict | None = None,
    ) -> dict:
        """Update a proposal. Only provided fields change.

        contract_ids replaces the proposal's contracts with these, in order (ids from list_contracts; [] includes
        none); see set_proposal_contracts. msa_template still works: on a proposal with contracts it swaps the MSA
        in the list (none removes it) and keeps the other contracts.

        validity sets the expiration date: {"mode": "default"} (the workspace's setting; the first saved export sets
        the date), {"mode": "date", "until": "2027-01-22"} (the last valid day) or {"mode": "off"} (no expiration).
        Set it only when the owner asks. It is refused while a review runs.

        offering_key binds the proposal to an offering (planning settings apply only while the proposal still has
        the default ones). review_gate overrides the offering's review gate for this proposal.

        status must be one of: draft, sent, pending, accepted, declined.
        campaign_ids replaces the attached campaign set.
        billing_rate_override: 0 means "do not show prices". It is not the same as no rate: send 0 only when the
        person says so themselves.
        include_charts: draw up to five charts on standard proposals (default true).
        include_glance: print the one-page Engagement at a Glance summary on standard proposals (default true).
        include_visuals: place the approved cover picture in standard documents (default true).
        msa_fields replaces the MSA placeholder overrides: any MSA-2026 placeholder key (e.g. client_entity_type,
        client_formation_jurisdiction, client_notice_address, governing_law_state), plus commitment_package
        (true turns on the Minimum Monthly Commitment / Early Termination / Transition fee provisions; then
        supply their amounts).
        See get_msa_fields for the filled values and what is still missing.
        support_annual_percent: optional ongoing support priced at this % of the total project price per year,
        paid in 12 monthly installments (shown in Pricing and the SOW). New proposals default to 15; 0 turns it off.
        payment_terms: structured terms {type: upwork_escrow|upwork_hourly|deposit_monthly|substantial_completion|net,
        advance_percent (default 20), review_days, net_days, weekly_hours_limit}; when set the writer uses them
        instead of parsing the constraint text. upwork_hourly bills weekly through an Upwork hourly contract with
        no advance and no escrow (weekly_hours_limit optional; blank uses the pricing model's weekly pace). An
        Upwork-safe proposal always gets Upwork terms: Upwork types set here are kept, other types become
        upwork_hourly for time-and-materials pricing and upwork_escrow otherwise.
        experience: {pinned: [ids], excluded: [ids]} for the past performance library (get_company_profile);
        pinned entries always appear in Relevant Experience, excluded never do, the writer picks the rest.
        """
        body = compact(
            title=title,
            project_name=project_name,
            status=status,
            notes=notes,
            msa_template=msa_template,
            campaign_ids_json=json.dumps(campaign_ids) if campaign_ids is not None else None,
            pricing_method=pricing_method,
            billing_rate_override=billing_rate_override,
            upwork_safe=upwork_safe,
            include_charts=include_charts,
            include_glance=include_glance,
            include_visuals=include_visuals,
            hide_scope_limitations=hide_scope_limitations,
            proposal_template=proposal_template,
            bid_context=bid_context,
            gov_attach_msa=gov_attach_msa,
            msa_fields=msa_fields,
            support_annual_percent=support_annual_percent,
            payment_terms=payment_terms,
            experience=experience,
            offering_key=offering_key,
            review_gate=review_gate,
            contract_ids=contract_ids,
            validity=validity,
        )
        return client.patch(f"/proposals/{proposal_id}", json=body)

    @mcp.tool()
    def get_proposal_contracts(proposal_id: str) -> dict:
        """List the contracts a proposal includes, in the order they print.

        Each item has the contract's name, kind, place in the list, its library version and the version a saved
        export froze (outdated is true when the library has a newer one), whether it was deleted from the library
        (archived), and its placeholders: `missing` (no value yet) and `placeholders` (client details printed as
        generic words). legacy_msa_template names the single MSA file of an older proposal with no list."""
        return client.get(f"/proposals/{proposal_id}/contracts")

    @mcp.tool()
    def set_proposal_contracts(
        proposal_id: str, contract_ids: list[str], refresh_contract_ids: list[str] | None = None
    ) -> dict:
        """Choose the contracts a proposal includes and their order (ids from list_contracts; any number up to 20;
        [] includes none). Contracts already on the list keep the text a saved export froze; name them in
        refresh_contract_ids to take the newest version from the library at the next export. The proposal's
        msa_template follows the first MSA in the list."""
        return client.put(f"/proposals/{proposal_id}/contracts",
                          json={"contract_ids": contract_ids, "refresh": refresh_contract_ids or []})

    @mcp.tool()
    def get_proposal_shows(proposal_id: UUID) -> dict:
        """Read which graphs a proposal shows and whether its at-a-glance page is on. Changes nothing.

        Each item in `graphs` has its name, label, on, state and reason: why it is not in the document although it is
        on, or what it uses when it is. add_as is the name that adds a graph a person has to add (the cone of
        uncertainty); tell the owner its reason first. `chosen` is the whole stored list, to change and send back with
        set_proposal_shows. glance is the at-a-glance page and glance_reason why it is not there although it is on.
        editable is false once the proposal was sent; locked_reason says so."""
        return client.get(f"/proposals/{proposal_id}/shows")

    @mcp.tool()
    def set_proposal_shows(
        proposal_id: UUID, graphs: list[Graph] | None = None, include_glance: bool | None = None
    ) -> dict:
        """Choose the graphs of a proposal and whether its at-a-glance page is on; it changes nothing else.

        graphs replaces the whole list: read `chosen` with get_proposal_shows, change it and send it back. [] shows no
        graphs. Omit graphs or include_glance to keep it as it is; one of them is required. A graph that is on is still
        left out when it cannot be drawn: read its state and reason in the answer, which is the same as
        get_proposal_shows gives. A proposal that was sent refuses the change (409)."""
        body = compact(graphs=graphs, include_glance=include_glance)
        if not body:
            raise ToolError("Give graphs, include_glance or both.")
        return client.patch(f"/proposals/{proposal_id}/shows", json=body)

    @mcp.tool()
    def get_msa_fields(proposal_id: str) -> dict:
        """Show how the proposal's MSA will be filled: template, whether exhibit tables bind into the
        Statement of Work as schedules, and every placeholder value.

        Client details (legal name, entity type, state of formation, notice address, signatory) that are blank
        print as generic words and are listed under `placeholders`; that is an export warning and never blocks.
        `missing` lists only the non-client fields that still print as blank lines and block the export;
        complete them by hand or via update_proposal msa_fields."""
        return client.get(f"/proposals/{proposal_id}/msa-fields")

    @mcp.tool()
    def delete_proposal(proposal_id: str) -> dict:
        """Delete a proposal and its related records and generated documents. This cannot be undone."""
        return client.delete(f"/proposals/{proposal_id}")
