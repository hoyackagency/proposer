"""REST and MCP parity: every route a commercial-template MCP tool calls exists, and none is an owner-only write."""
from app.core.auth import MEMBER_OFFERING_WRITES, READ_METHODS
from tests.test_auth_routes import _api_operations

MCP_ROUTES = {  # tool -> route template; the same calls as CASES in mcp-server/tests/test_offer_template_tools.py
    "list_offering_templates": ("GET", "/offering-templates"),
    "get_offering_template": ("GET", "/offering-templates/{commercial_template}"),
    "list_sample_offerings": ("GET", "/offering-templates/{commercial_template}/samples"),
    "list_offering_blueprints": ("GET", "/offering-blueprints"),
    "get_offering_blueprint": ("GET", "/offering-blueprints/{blueprint_id}"),
    "import_sample_offering": ("POST", "/offerings/import-sample"),
    "clone_offering": ("POST", "/offerings/{key}/clone"),
    "get_offering_commercial": ("GET", "/offerings/{key}/commercial"),
    "update_offering_commercial": ("PUT", "/offerings/{key}/commercial"),
    "validate_offering": ("POST", "/offerings/{key}/commercial/validate"),
    "list_offering_versions": ("GET", "/offerings/{key}/versions"),
    "get_offering_version": ("GET", "/offerings/{key}/versions/{number}"),
    "get_offering_discovery_requirements": ("GET", "/offerings/{key}/discovery-schema"),
    "calculate_offering_price": ("POST", "/offerings/{key}/quote-preview"),
    "simulate_offering_margin": ("POST", "/offerings/{key}/simulate"),
    "list_labor_roles": ("GET", "/labor-roles"),
    "list_catalog_cost_versions": ("GET", "/catalog/items/{item_id}/cost-versions"),
}


def test_every_mcp_route_exists_and_none_is_an_owner_write():
    served = {(method, path.removeprefix("/api/v1")) for method, path in _api_operations()}
    called = set(MCP_ROUTES.values())
    assert len(MCP_ROUTES) == 17 and called <= served
    # The role rule of require_caller: a read needs a viewer; a write under the offering, catalog, campaign, template
    # and labor-role prefixes needs an owner unless it is in MEMBER_OFFERING_WRITES. So every tool is a read or one of
    # those member writes.
    writes = {(method, path.strip("/")) for method, path in called if method not in READ_METHODS}
    assert writes and writes <= MEMBER_OFFERING_WRITES
    assert {method for method, path in called if (method, path.strip("/")) not in writes} == {"GET"}
    # A blueprint is read and imported through MCP; saving and changing one (POST, PATCH) are owner calls with no tool.
    assert {method for method, path in called if path.startswith("/offering-blueprints")} == {"GET"}
    assert {("POST", "/offering-blueprints"), ("PATCH", "/offering-blueprints/{blueprint_id}")} <= served - called
