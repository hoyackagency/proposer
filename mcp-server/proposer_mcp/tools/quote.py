"""Quote lines, the item catalog and offering items.

A quote line is one priced thing on a proposal: a recurring service, a one-time fee, a physical or digital good, a
license or a usage item. Lines are stored apart from the draft. Editing quote lines never starts another review; while
the automatic review is running, line and terms changes are refused (409), so wait until get_review_status is terminal.
Hours-based pricing stays in the draft; get_quote shows it as read-only labor lines.

Ids that go into a path are typed as UUIDs, and an offering key is limited to its own character set, so a tool argument
cannot carry path text (such as "x?" or "../") to a different route.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field

from ..client import ProposerClient
from ._util import compact

ItemKind = Literal["recurring_service", "one_time_fee", "physical_good", "digital_good", "usage"]
Billing = Literal["one_time", "monthly", "quarterly", "semiannual", "annual", "usage"]
Renewal = Literal["renew", "month_to_month", "end"]
DepositBasis = Literal["labor_only", "one_time_percent", "contract_value_percent", "recurring_periods"]
DepositPeriod = Literal["month", "quarter", "half", "year"]
Requirement = Literal["required", "optional"]
OfferingKey = Annotated[str, Field(pattern=r"^[a-z0-9_]{2,64}$")]


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def list_catalog_items(kind: ItemKind | None = None, q: str | None = None, include_inactive: bool = False) -> list:
        """List the item catalog: reusable priced things (services, fees, goods, licenses, usage) a quote line can start from.

        Active items only by default; include_inactive=true returns active and inactive items (two requests, active
        first). kind filters by item kind; q matches the name, SKU or description. Rows include unit_cost, which is
        internal and never client-facing.
        """
        base = compact(kind=kind, q=q)
        if not include_inactive:
            return client.get("/catalog/items", params=base or None)
        active = client.get("/catalog/items", params={**base, "active": "true"})
        inactive = client.get("/catalog/items", params={**base, "active": "false"})
        return list(active) + list(inactive)

    @mcp.tool()
    def create_catalog_item(
        name: str,
        kind: ItemKind,
        billing: Billing,
        unit_price: float,
        sku: str | None = None,
        description: str | None = None,
        unit: str | None = None,
        unit_cost: float | None = None,
        taxable: bool | None = None,
        default_term_months: int | None = None,
        deposit_included: bool | None = None,
        active: bool | None = None,
        source: str | None = None,
    ) -> dict:
        """Add an item to the catalog. unit_price is what the client pays per unit (USD).

        kind is recurring_service (billed monthly, quarterly, semiannual or annual), one_time_fee or physical_good
        (billed one_time), digital_good (one_time or any recurring period) or usage (billed usage); a kind and billing
        that do not fit each other are refused. unit_cost is your own internal cost: it is never shown to the client
        or sent to the writer or the reviewers. deposit_included says whether this item counts toward the advance
        when the proposal's deposit basis includes it. Only provided fields are sent; the server fills defaults.
        """
        body = compact(
            name=name, kind=kind, billing=billing, unit_price=unit_price, sku=sku, description=description, unit=unit,
            unit_cost=unit_cost, taxable=taxable, default_term_months=default_term_months,
            deposit_included=deposit_included, active=active, source=source,
        )
        return client.post("/catalog/items", json=body)

    @mcp.tool()
    def update_catalog_item(
        item_id: UUID,
        name: str | None = None,
        kind: ItemKind | None = None,
        billing: Billing | None = None,
        unit_price: float | None = None,
        sku: str | None = None,
        description: str | None = None,
        unit: str | None = None,
        unit_cost: float | None = None,
        taxable: bool | None = None,
        default_term_months: int | None = None,
        deposit_included: bool | None = None,
        active: bool | None = None,
        source: str | None = None,
    ) -> dict:
        """Update a catalog item. Only provided fields change. Quote lines already made from the item keep the price
        and name they were given, so a price change here does not reach existing quotes. Set active=false to retire
        an item. unit_cost is internal and never client-facing."""
        body = compact(
            name=name, kind=kind, billing=billing, unit_price=unit_price, sku=sku, description=description, unit=unit,
            unit_cost=unit_cost, taxable=taxable, default_term_months=default_term_months,
            deposit_included=deposit_included, active=active, source=source,
        )
        return client.patch(f"/catalog/items/{item_id}", json=body)

    @mcp.tool()
    def delete_catalog_item(item_id: UUID) -> Any:
        """Delete a catalog item (cannot be undone). Quote lines made from it keep their own name and price; their
        item_id becomes empty. Consider update_catalog_item(active=false) to retire it instead."""
        return client.delete(f"/catalog/items/{item_id}")

    @mcp.tool()
    def list_offering_items(key: OfferingKey) -> list:
        """List the catalog items an offering (line of business) brings with it, each with its quantity,
        requirement (required or optional), scope_note, and any price or term override. apply_offering_items copies
        these onto a proposal."""
        return client.get(f"/offerings/{key}/items")

    @mcp.tool()
    def set_offering_item(
        key: OfferingKey,
        item_id: UUID,
        quantity: float = 1,
        requirement: Requirement = "required",
        scope_note: str = "",
        unit_price: float | None = None,
        term_months: int | None = None,
    ) -> dict:
        """Attach a catalog item to an offering, or replace its mapping (this call writes the whole mapping).
        requirement is required (apply_offering_items copies it onto the quote as a line) or optional (a pick list
        entry that apply_offering_items does not copy; a person or agent adds it by hand with add_quote_line).
        scope_note becomes the scope statement of the lines created from it. unit_price and term_months override the catalog values for
        this offering only; leave them out to use the catalog's."""
        body = compact(
            item_id=str(item_id), quantity=quantity, requirement=requirement, scope_note=scope_note,
            unit_price=unit_price, term_months=term_months,
        )
        return client.put(f"/offerings/{key}/items/{item_id}", json=body)

    @mcp.tool()
    def remove_offering_item(key: OfferingKey, item_id: UUID) -> Any:
        """Detach a catalog item from an offering. Quotes that already took the item keep their lines."""
        return client.delete(f"/offerings/{key}/items/{item_id}")

    @mcp.tool()
    def get_quote(proposal_id: UUID) -> dict:
        """Read a proposal's quote: lines, terms, totals and preset term choices (internal view).

        A quote line is one priced thing on the proposal. Hours-based pricing stays in the draft and appears here as
        read-only labor lines (id and unit_cost empty); change those through the draft, not through quote tools. Lines
        include unit_cost, which is internal and never reaches a client document. hours_allowance (the hours the price adds
        for the unexpected) is for the firm only too: never repeat it to the buyer.

        offers is the discount on the project and the day the offer ends; a line with an offer is given for free (a price
        of 0 alone never means free). Only a signed-in person can grant, change or remove these, in the app. offers.problem
        says why an export is refused now. When a proposal is marked accepted after its offer ended, the app asks a person
        which price holds.
        """
        return client.get(f"/proposals/{proposal_id}/quote")

    @mcp.tool()
    def add_quote_line(
        proposal_id: UUID,
        scope_ref: str,
        item_id: UUID | None = None,
        quantity: float = 1,
        name: str | None = None,
        kind: ItemKind | None = None,
        billing: Billing | None = None,
        unit_price: float | None = None,
        description: str | None = None,
        unit: str | None = None,
        unit_cost: float | None = None,
        taxable: bool | None = None,
        term_months: int | None = None,
        deposit_included: bool | None = None,
        optional: bool = False,
        quantity_basis: str | None = None,
        clin: str | None = None,
        position: int | None = None,
    ) -> dict:
        """Add a quote line to a proposal: one priced thing (recurring service, one-time fee, good, license or usage).

        scope_ref is required: the scope statement this line covers (for example the deliverable or work item it
        pays for), in the proposal's own words. Give either item_id (a catalog item; name, kind, billing and price
        come from it, and any of those you also pass override it for this line) or the full set name, kind, billing
        and unit_price for an ad hoc line. Kind and billing must fit (recurring_service: monthly, quarterly,
        semiannual or annual; one_time_fee and physical_good: one_time; digital_good: one_time or recurring; usage:
        usage). optional=true shows it as an optional line that is not in the totals. unit_cost is your own internal
        cost: it is never shown to the client or sent to the writer or the reviewers. The line keeps its own price and name afterward, even if the catalog item changes.
        Standard proposals only; a Gov proposal returns 409. Editing quote lines never starts another review; while
        the automatic review is running, line and terms changes are refused (409), so wait until get_review_status
        is terminal.
        """
        body = compact(
            scope_ref=scope_ref, item_id=str(item_id) if item_id else None, quantity=quantity, name=name, kind=kind,
            billing=billing, unit_price=unit_price, description=description, unit=unit, unit_cost=unit_cost,
            taxable=taxable, term_months=term_months, deposit_included=deposit_included, optional=optional,
            quantity_basis=quantity_basis, clin=clin, position=position,
        )
        return client.post(f"/proposals/{proposal_id}/quote/lines", json=body)

    @mcp.tool()
    def update_quote_line(
        proposal_id: UUID,
        line_id: UUID,
        scope_ref: str | None = None,
        name: str | None = None,
        kind: ItemKind | None = None,
        billing: Billing | None = None,
        quantity: float | None = None,
        unit_price: float | None = None,
        description: str | None = None,
        unit: str | None = None,
        unit_cost: float | None = None,
        taxable: bool | None = None,
        term_months: int | None = None,
        deposit_included: bool | None = None,
        optional: bool | None = None,
        quantity_basis: str | None = None,
        clin: str | None = None,
        position: int | None = None,
    ) -> dict:
        """Change a stored quote line. Only provided fields change (a field left out stays as it is). Changing kind
        or billing must leave a valid pair (see add_quote_line). scope_ref, when given, is the scope statement the
        line covers and cannot be blank. unit_cost is internal and never client-facing. Labor lines from get_quote
        are not stored lines and cannot be edited here. Editing quote lines never starts another review; while the
        automatic review is running, this returns 409, so wait until get_review_status is terminal."""
        body = compact(
            scope_ref=scope_ref, name=name, kind=kind, billing=billing, quantity=quantity, unit_price=unit_price,
            description=description, unit=unit, unit_cost=unit_cost, taxable=taxable, term_months=term_months,
            deposit_included=deposit_included, optional=optional, quantity_basis=quantity_basis, clin=clin,
            position=position,
        )
        return client.patch(f"/proposals/{proposal_id}/quote/lines/{line_id}", json=body)

    @mcp.tool()
    def delete_quote_line(proposal_id: UUID, line_id: UUID) -> Any:
        """Delete a stored quote line (cannot be undone). Never starts another review; while the automatic review is
        running, this returns 409, so wait until get_review_status is terminal."""
        return client.delete(f"/proposals/{proposal_id}/quote/lines/{line_id}")

    @mcp.tool()
    def set_quote_terms(
        proposal_id: UUID,
        term_months: int = 12,
        renewal: Renewal = "renew",
        deposit_basis: DepositBasis = "labor_only",
        deposit_period: DepositPeriod | None = None,
    ) -> dict:
        """Set the proposal's quote terms; this call writes all of them. term_months is the contract length (1-120).
        renewal is renew, month_to_month or end. deposit_basis decides what is due at signing:
        labor_only: only the project deposit (the advance percentage of the labor price);
        one_time_percent: also the advance percentage of the one-time items;
        contract_value_percent: the advance percentage of the full contract value;
        recurring_periods: recurring fees up front for one month, quarter, half or year, set by deposit_period
        (month, quarter, half or year; required for this basis and refused for the others).
        Returns the quote with its recomputed totals. While the automatic review is running, this returns 409, so
        wait until get_review_status is terminal."""
        body = compact(
            term_months=term_months, renewal=renewal, deposit_basis=deposit_basis, deposit_period=deposit_period,
        )
        return client.put(f"/proposals/{proposal_id}/quote/terms", json=body)

    @mcp.tool()
    def apply_offering_items(proposal_id: UUID) -> dict:
        """Copy the proposal's required offering items (list_offering_items) onto its quote as lines; optional items
        are not copied (add them by hand with add_quote_line). The proposal must be bound to an offering. Lines already
        on the quote are kept; read the returned quote to see the result. While the automatic review is running, this
        returns 409, so wait until get_review_status is terminal."""
        return client.post(f"/proposals/{proposal_id}/quote/apply-offering")

    @mcp.tool()
    def freeze_quote(proposal_id: UUID, reason: str = "manual") -> dict:
        """Save a frozen, hashed copy of the quote as it stands (a numbered version), for example when a proposal is
        sent. reason is a short label. Later line edits do not change a frozen version."""
        return client.post(f"/proposals/{proposal_id}/quote/versions", json={"reason": reason})

    @mcp.tool()
    def list_quote_versions(proposal_id: UUID) -> list:
        """List the proposal's frozen quote versions (number, reason, content hash, time), without their content."""
        return client.get(f"/proposals/{proposal_id}/quote/versions")
