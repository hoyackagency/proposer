"""REST and MCP parity: every route a commercial-template MCP tool calls exists, and none is an owner-only write."""
from tests.test_auth_routes import _api_operations

MCP_ROUTES = {  # tool -> route template; the same calls as CASES in mcp-server/tests/test_offer_template_tools.py
    "list_offering_templates": ("GET", "/offering-templates"),
    "get_offering_template": ("GET", "/offering-templates/{commercial_template}"),
    "list_sample_offerings": ("GET", "/offering-templates/{commercial_template}/samples"),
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
OWNER_ONLY = {("PUT", "/offering-templates/{commercial_template}/activation"), ("POST", "/offerings/{key}/versions"),
              ("POST", "/offerings/{key}/archive"), ("POST", "/catalog/items/{item_id}/cost-versions"),
              ("POST", "/labor-roles"), ("PATCH", "/labor-roles/{role_id}")}


def test_every_mcp_route_exists_and_none_is_an_owner_write():
    served = {(method, path.removeprefix("/api/v1")) for method, path in _api_operations()}
    called = set(MCP_ROUTES.values())
    assert len(MCP_ROUTES) == 15 and called <= served
    assert OWNER_ONLY <= served and not OWNER_ONLY & called
