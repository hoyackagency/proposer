"""Commercial-template (templated offering) tools: thin proxies over the offering-template routes.

A templated offering is an offering with a commercial template (managed_services, software_development); the "engine offer" is
unrelated. Owner actions (publish, archive, template activation, cost versions, labor-role writes) have no tool. An
offering blueprint (a saved starting point) is listed, read and imported here; saving, renaming, sharing and archiving
one are owner actions too, and have no tool.

Ids that go into a path are typed (a pattern, an integer or a UUID), so a tool argument cannot carry path text (such
as "x?" or "../") to a different route. The client relays only `detail` from a refusal, so the backend writes what to
fix into it.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..client import ProposerClient
from ._util import compact

TemplateKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")]
OfferingKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")]  # OFFERING_KEY_PATTERN, backend/app/schemas/offering.py
ImportKey = Annotated[str, Field(pattern=r"^[!-~]{1,255}$")]  # SampleImportRequest.import_key (record 9.7)
IsoDate = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
VersionNumber = Annotated[int, Field(ge=1)]
Mode = Literal["firm", "indicative"]
Choices = dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")], str]  # a template's named choices; Managed Services takes none


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def list_offering_templates() -> list:
        """List commercial templates (the pricing engine behind a templated offering) with `enabled` for this organization.

        Templates: managed_services, software_development.

        A template nobody enabled is disabled: import, clone, publish and price previews answer 409 until an owner
        enables it through the Proposer API.
        """
        return client.get("/offering-templates")

    @mcp.tool()
    def get_offering_template(commercial_template: TemplateKey) -> dict:
        """Get one commercial template with `configuration_schema`, the schema of the config update_offering_commercial takes."""
        return client.get(f"/offering-templates/{commercial_template}")

    @mcp.tool()
    def list_sample_offerings(commercial_template: TemplateKey) -> list:
        """List a commercial template's sample offerings; every price and cost in a sample is null."""
        return client.get(f"/offering-templates/{commercial_template}/samples")

    @mcp.tool()
    def list_offering_blueprints(
        commercial_template: TemplateKey | None = None, include_archived: bool | None = None
    ) -> list:
        """List offering blueprints: saved starting points for a templated offering, with no price or cost in them.

        Returns this organization's own blueprints and the ones shared with every organization; `mine` tells them
        apart. Each row has a `summary` (counts of drivers, components, activities and catalog entries) and no
        content: read one with get_offering_blueprint. `include_archived=true` adds this organization's archived
        ones; `commercial_template` keeps one template's. Saving, renaming, sharing and archiving a blueprint are owner
        actions with no tool.
        """
        params = compact(commercial_template=commercial_template, include_archived=include_archived)
        return client.get("/offering-blueprints", params=params or None)

    @mcp.tool()
    def get_offering_blueprint(blueprint_id: UUID) -> dict:
        """Get one offering blueprint with its `content`: the offering text, catalog entries and blank configuration.

        The content holds an offering's structure and no price, cost or supplier term: every such number is null.
        Start an offering from it with import_sample_offering and `blueprint_id`. A blueprint of another organization
        that is not shared answers 404. Changing a blueprint is an owner action with no tool.
        """
        return client.get(f"/offering-blueprints/{blueprint_id}")

    @mcp.tool()
    def import_sample_offering(
        offering_key: OfferingKey,
        import_key: ImportKey,
        sample_key: str | None = None,
        blueprint_id: UUID | None = None,
        name: str | None = None,
        catalog_mapping: dict | None = None,
        dry_run: bool | None = None,
    ) -> dict:
        """Import a sample offering, or an offering blueprint, as an inactive draft with no prices.

        Pass exactly one of `sample_key` (from list_sample_offerings) or `blueprint_id` (from
        list_offering_blueprints). Creates an inactive draft with no prices, and the source's catalog items at price 0
        with no cost. `import_key` (1 to 255 printable characters, no spaces) is the idempotency key: the same key
        returns the draft already made, whatever else is sent. `dry_run=true` previews and writes nothing. When a
        catalog item of the source already exists the import is refused (409) and the refusal text names the items to
        map: pass them in `catalog_mapping` (sample item key to existing catalog item id). An archived blueprint is
        refused (409). The draft shows in list_campaigns as an inactive row: never attach it to a proposal, and never
        report it as published.
        """
        if (sample_key is None) == (blueprint_id is None):
            raise ToolError("Pass exactly one of sample_key or blueprint_id.")
        source = {"sample_key": sample_key} if blueprint_id is None else {"blueprint_id": str(blueprint_id)}
        body = {**source, "offering_key": offering_key, "import_key": import_key}
        body.update(compact(name=name, catalog_mapping=catalog_mapping, dry_run=dry_run))
        return client.post("/offerings/import-sample", json=body)

    @mcp.tool()
    def clone_offering(key: OfferingKey, offering_key: OfferingKey, name: str) -> dict:
        """Copy a templated offering into a new, independent inactive draft.

        The draft copies the source's configuration, item prices and billing rate. An archived offering cannot be
        cloned. The draft shows in list_campaigns as an inactive row: never attach it
        to a proposal, and never report it as published.
        """
        return client.post(f"/offerings/{key}/clone", json={"offering_key": offering_key, "name": name})

    @mcp.tool()
    def get_offering_commercial(key: OfferingKey) -> dict:
        """Get an offering's working commercial config, status, revision and `has_unpublished_changes`."""
        return client.get(f"/offerings/{key}/commercial")

    @mcp.tool()
    def update_offering_commercial(key: OfferingKey, config: dict, expected_revision: int) -> dict:
        """Replace an offering's whole working commercial config; a null inside it stays null.

        `expected_revision` is the revision last read; a stale one returns 409 and the text states the current
        revision: read again and reapply. A config the template refuses returns 422 and the text lists the fields to
        fix, one `<path>: <message>` per line. Changes the draft only; publishing is an owner action through the
        Proposer API.
        """
        return client.put(f"/offerings/{key}/commercial", json={"config": config, "expected_revision": expected_revision})

    @mcp.tool()
    def validate_offering(key: OfferingKey) -> dict:
        """Validate an offering's working config; returns `issues` (path, code, severity, message, remediation) and `ok`.

        Publishing needs `ok`.
        """
        return client.post(f"/offerings/{key}/commercial/validate")

    @mcp.tool()
    def list_offering_versions(key: OfferingKey) -> list:
        """List an offering's published versions: numbered, immutable."""
        return client.get(f"/offerings/{key}/versions")

    @mcp.tool()
    def get_offering_version(key: OfferingKey, number: VersionNumber) -> dict:
        """Get one published offering version with its content and `content_hash`."""
        return client.get(f"/offerings/{key}/versions/{number}")

    @mcp.tool()
    def get_offering_discovery_requirements(
        key: OfferingKey, version: VersionNumber | None = None, selected: list[str] | None = None
    ) -> dict:
        """List the quantities that must be learned from the customer to price an offering.

        A quantity needed only by an optional component that is not in `selected` is omitted. `version` reads a
        published version instead of the draft.
        """
        return client.get(f"/offerings/{key}/discovery-schema", params=compact(version=version, selected=selected) or None)

    @mcp.tool()
    def calculate_offering_price(
        key: OfferingKey,
        quantities: dict | None = None,
        selected_optional: list[str] | None = None,
        mode: Mode | None = None,
        as_of: IsoDate | None = None,
        discount_percent: float | str | None = None,
        term_months: int | None = None,
        complexity: list[str] | None = None,
        choices: Choices | None = None,
        version: VersionNumber | None = None,
    ) -> dict:
        """Preview an offering's price; it saves nothing and is written to no proposal.

        `quantities` maps a driver key to `{value, source, low, high}`; pass a quantity you do not know as
        `{"value": null, "source": "unknown"}`, never as zero (zero means the customer has none). With mode `firm` an
        unknown required quantity blocks the quote. `as_of` (YYYY-MM-DD) cannot be after today: a later date is
        refused (422). `discount_percent` takes a number or a string; a string such as `"7.5"` is exact. `complexity` lists
        the keys of the complexity factors that apply; a key the offering does not define is refused. Money comes
        back as strings. `choices` maps a template's named choices to a value; Software Development takes
        `engagement_kind`, `tier` and `billing`, and Managed Services refuses any choice (`unknown_choice`). An
        `approval_required` issue needs the owner. Costs and margins are internal, never client
        figures.
        """
        body = compact(
            quantities=quantities, selected_optional=selected_optional, mode=mode, as_of=as_of,
            discount_percent=discount_percent, term_months=term_months, complexity=complexity, choices=choices, version=version,
        )
        return client.post(f"/offerings/{key}/quote-preview", json=body)

    @mcp.tool()
    def simulate_offering_margin(
        key: OfferingKey,
        scenarios: list[dict] | None = None,
        quantities: dict | None = None,
        selected_optional: list[str] | None = None,
        mode: Mode | None = None,
        as_of: IsoDate | None = None,
        discount_percent: float | str | None = None,
        term_months: int | None = None,
        complexity: list[str] | None = None,
        choices: Choices | None = None,
        version: VersionNumber | None = None,
    ) -> dict:
        """Compare margin scenarios for an offering; saves nothing.

        Leave `scenarios` out (or empty) to run the offering's default scenarios. A scenario is `{name,
        monthly_labor_hours, labor_hours_multiplier, quantities, discount_percent}`; `complexity` lists the complexity
        factor keys that apply to every scenario. Results are internal, never client figures; a caller not allowed internal pricing gets 403. Pass unknown
        quantities as unknown, never as zero. `choices` is as in calculate_offering_price. `as_of` cannot be after today (422).
        """
        body = compact(
            quantities=quantities, selected_optional=selected_optional, mode=mode, as_of=as_of,
            discount_percent=discount_percent, term_months=term_months, complexity=complexity, choices=choices, version=version,
        )
        return client.post(f"/offerings/{key}/simulate", json={"scenarios": scenarios or [], **body})

    @mcp.tool()
    def list_labor_roles() -> list:
        """List labor roles; costs are internal. Roles are written by an owner through the Proposer API."""
        return client.get("/labor-roles")

    @mcp.tool()
    def list_catalog_cost_versions(item_id: UUID) -> list:
        """List a catalog item's dated cost versions; costs are internal.

        A new one is entered by an owner through the Proposer API.
        """
        return client.get(f"/catalog/items/{item_id}/cost-versions")
