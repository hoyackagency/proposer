"""Commercial-template tools are thin proxies: assert the HTTP calls they make."""
import asyncio
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from proposer_mcp.client import ProposerClient, caller_key
from proposer_mcp.server import build_server

from .test_planning_tools import FakeClient, call, tool_names

ITEM = "11111111-1111-4111-8111-111111111111"
BLUEPRINT = "22222222-2222-4222-8222-222222222222"
K = "/offerings/acme_it"
CONFIG = {"commercial_template": "managed_services", "package": None, "components": []}
QTY = {"users": {"value": "50", "source": "confirmed"}, "servers": {"value": None, "source": "unknown"}}
SCEN = [{"name": "stress", "monthly_labor_hours": "60"}]
FULL = {"quantities": QTY, "selected_optional": ["voip"], "mode": "firm", "as_of": "2026-12-05",
        "discount_percent": "7.5", "term_months": 12, "version": 2}  # "7.5" must arrive as that string, not a float
IMPORT = {"sample_key": "managed_it", "offering_key": "acme_it", "import_key": "i-1"}
MAPPED = {**IMPORT, "name": "Acme IT", "catalog_mapping": {"rmm": ITEM}, "dry_run": True}
FROM_BLUEPRINT = {"blueprint_id": BLUEPRINT, "offering_key": "acme_lawn", "import_key": "i-2"}  # the id as a string
CHOICES = {"engagement_kind": "brownfield", "tier": "poc", "billing": "actual_hours"}
EDIT = {"config": CONFIG, "expected_revision": 3}  # the null inside config must survive
CASES = [  # (tool, arguments, the one call it makes)
    ("list_offering_templates", {}, ("GET", "/offering-templates", None, None)),
    ("get_offering_template", {"commercial_template": "managed_services"},
     ("GET", "/offering-templates/managed_services", None, None)),
    ("list_sample_offerings", {"commercial_template": "managed_services"},
     ("GET", "/offering-templates/managed_services/samples", None, None)),
    ("list_offering_blueprints", {}, ("GET", "/offering-blueprints", None, None)),
    ("list_offering_blueprints", {"commercial_template": "managed_services", "include_archived": True},
     ("GET", "/offering-blueprints", {"commercial_template": "managed_services", "include_archived": True}, None)),
    ("get_offering_blueprint", {"blueprint_id": BLUEPRINT}, ("GET", f"/offering-blueprints/{BLUEPRINT}", None, None)),
    ("import_sample_offering", IMPORT, ("POST", "/offerings/import-sample", None, IMPORT)),
    ("import_sample_offering", MAPPED, ("POST", "/offerings/import-sample", None, MAPPED)),
    ("import_sample_offering", FROM_BLUEPRINT, ("POST", "/offerings/import-sample", None, FROM_BLUEPRINT)),
    ("clone_offering", {"key": "acme_it", "offering_key": "acme_gold", "name": "Gold"},
     ("POST", f"{K}/clone", None, {"offering_key": "acme_gold", "name": "Gold"})),
    ("get_offering_commercial", {"key": "acme_it"}, ("GET", f"{K}/commercial", None, None)),
    ("update_offering_commercial", {"key": "acme_it", **EDIT}, ("PUT", f"{K}/commercial", None, EDIT)),
    ("validate_offering", {"key": "acme_it"}, ("POST", f"{K}/commercial/validate", None, None)),
    ("list_offering_versions", {"key": "acme_it"}, ("GET", f"{K}/versions", None, None)),
    ("get_offering_version", {"key": "acme_it", "number": 2}, ("GET", f"{K}/versions/2", None, None)),
    ("get_offering_discovery_requirements", {"key": "acme_it"}, ("GET", f"{K}/discovery-schema", None, None)),
    ("get_offering_discovery_requirements", {"key": "acme_it", "version": 2, "selected": ["voip", "backup"]},
     ("GET", f"{K}/discovery-schema", {"version": 2, "selected": ["voip", "backup"]}, None)),
    ("calculate_offering_price", {"key": "acme_it", "quantities": QTY},
     ("POST", f"{K}/quote-preview", None, {"quantities": QTY})),  # the unknown quantity is sent as null
    ("calculate_offering_price", {"key": "acme_it", **FULL}, ("POST", f"{K}/quote-preview", None, FULL)),
    ("calculate_offering_price", {"key": "acme_it", "discount_percent": 5},
     ("POST", f"{K}/quote-preview", None, {"discount_percent": 5})),
    ("simulate_offering_margin", {"key": "acme_it", "scenarios": SCEN, "quantities": QTY},
     ("POST", f"{K}/simulate", None, {"scenarios": SCEN, "quantities": QTY})),
    ("simulate_offering_margin", {"key": "acme_it", "scenarios": SCEN, **FULL},  # version, discount, mode, as_of, ...
     ("POST", f"{K}/simulate", None, {"scenarios": SCEN, **FULL})),
    ("calculate_offering_price", {"key": "acme_it", "complexity": ["legacy", "after_hours"]},
     ("POST", f"{K}/quote-preview", None, {"complexity": ["legacy", "after_hours"]})),
    ("simulate_offering_margin", {"key": "acme_it"},  # no scenarios: the offering's default scenarios run
     ("POST", f"{K}/simulate", None, {"scenarios": []})),
    ("simulate_offering_margin", {"key": "acme_it", "scenarios": SCEN, "complexity": ["legacy"]},
     ("POST", f"{K}/simulate", None, {"scenarios": SCEN, "complexity": ["legacy"]})),
    ("calculate_offering_price", {"key": "acme_it", "choices": CHOICES},
     ("POST", "/offerings/acme_it/quote-preview", None, {"choices": CHOICES})),
    ("simulate_offering_margin", {"key": "acme_it", "scenarios": SCEN, "choices": CHOICES, "version": 1},
     ("POST", "/offerings/acme_it/simulate", None, {"scenarios": SCEN, "choices": CHOICES, "version": 1})),
    ("list_labor_roles", {}, ("GET", "/labor-roles", None, None)),
    ("list_catalog_cost_versions", {"item_id": ITEM}, ("GET", f"/catalog/items/{ITEM}/cost-versions", None, None)),
]
TOOLS = list(dict.fromkeys(name for name, _args, _sent in CASES))
BASE_ARGS = {name: args for name, args, _sent in reversed(CASES)}  # each tool's first case
# (tool, argument) for every argument a tool puts into its path, read off the calls in CASES
PATH_ARGS = sorted(dict.fromkeys(
    (name, arg) for name, args, (_m, path, _p, _b) in CASES for arg, value in args.items()
    if isinstance(value, (str, int)) and not isinstance(value, bool) and f"/{value}" in path))
ACME_KEY, GLOBEX_KEY = "prop_" + "a" * 40, "prop_" + "g" * 40


def test_seventeen_tools_and_no_owner_action():
    names = tool_names(build_server(FakeClient()))
    assert len(TOOLS) == 17 and set(TOOLS) <= names and len(names) == 145
    # A blueprint is read and imported from here; saving, renaming, sharing and archiving one have no tool.
    assert {n for n in names if "blueprint" in n} == {"list_offering_blueprints", "get_offering_blueprint"}
    assert not [n for n in names if any(w in n for w in ("share", "capture", "save_"))]
    assert not [n for n in names if any(w in n for w in ("publish", "archive", "activat", "approv", "overrid"))]
    assert not {"create_labor_role", "update_labor_role", "create_catalog_cost_version", "update_vendor_cost"} & names


def test_every_tool_proxies_its_route():
    fake = FakeClient()
    mcp = build_server(fake)
    for name, args, _sent in CASES:
        call(mcp, name, args)
    assert fake.calls == [sent for _name, _args, sent in CASES]


def test_path_arguments_are_read_off_every_tool():
    assert len(PATH_ARGS) == 14 and {name for name, _arg in PATH_ARGS} == set(TOOLS) - {
        "list_offering_templates", "list_offering_blueprints", "import_sample_offering", "list_labor_roles"}


@pytest.mark.parametrize("bad", ["x?y=1", "../a", "a/b", "a#b", "Acme", ""])
@pytest.mark.parametrize("name,arg", PATH_ARGS)
def test_path_arguments_cannot_carry_path_text(name, arg, bad):
    fake = FakeClient()
    with pytest.raises(ToolError):
        call(build_server(fake), name, {**BASE_ARGS[name], arg: bad})
    assert fake.calls == []


@pytest.mark.parametrize("bad", ["has space", "", "k" * 256, "tab\there"])
def test_import_key_matches_the_backend_pattern(bad):
    fake = FakeClient()
    with pytest.raises(ToolError, match="import_key"):
        call(build_server(fake), "import_sample_offering", {**IMPORT, "import_key": bad})
    assert fake.calls == []


@pytest.mark.parametrize("sources", [{}, {"sample_key": "managed_it", "blueprint_id": BLUEPRINT}])
def test_an_import_names_exactly_one_source(sources):  # SampleImportRequest._one_source, refused before any call
    fake = FakeClient()
    with pytest.raises(ToolError, match="exactly one of sample_key or blueprint_id"):
        call(build_server(fake), "import_sample_offering", {"offering_key": "acme_it", "import_key": "i-1", **sources})
    assert fake.calls == []


@pytest.mark.parametrize("bad", ["not-a-uuid", "x?y=1", "../a", ""])
def test_an_import_blueprint_id_is_a_uuid(bad):  # SampleImportRequest.blueprint_id
    fake = FakeClient()
    with pytest.raises(ToolError, match="blueprint_id"):
        call(build_server(fake), "import_sample_offering", {**FROM_BLUEPRINT, "blueprint_id": bad})
    assert fake.calls == []


def test_a_blueprint_refusal_relays_its_detail():  # same relaying as the other tools: `detail`, never `code`
    def backend(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": f"Offering blueprint {BLUEPRINT} not found.", "code": "blueprint_not_found"})

    client = ProposerClient(base_url="http://backend/api/v1", api_key="prop_" + "s" * 40)
    client._client = httpx.Client(base_url=client.base_url, headers=client._client.headers,
                                  transport=httpx.MockTransport(backend))
    mcp = build_server(client)
    for name, args in (("get_offering_blueprint", {"blueprint_id": BLUEPRINT}), ("import_sample_offering", FROM_BLUEPRINT)):
        with pytest.raises(ToolError, match=f"404: Offering blueprint {BLUEPRINT} not found") as refused:
            call(mcp, name, args)
        assert "blueprint_not_found" not in str(refused.value)


def test_a_call_runs_as_the_callers_key_and_a_refusal_returns_no_data():  # AC-16, the MCP side
    sent: list[tuple[str, str | None]] = []

    def backend(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, request.headers.get("authorization")))
        if request.headers.get("authorization") == f"Bearer {ACME_KEY}":
            return httpx.Response(200, json={"offering_key": "acme_it", "status": "draft"})
        return httpx.Response(404, json={"detail": "Offering 'acme_it' not found", "code": "offering_not_found"})

    client = ProposerClient(base_url="http://backend/api/v1", api_key="prop_" + "s" * 40)
    client._client = httpx.Client(base_url=client.base_url, headers=client._client.headers,
                                  transport=httpx.MockTransport(backend))
    mcp = build_server(client)
    token = caller_key.set(ACME_KEY)
    try:
        call(mcp, "get_offering_commercial", {"key": "acme_it"})
        caller_key.set(GLOBEX_KEY)
        with pytest.raises(ToolError, match="404: Offering 'acme_it' not found") as refused:
            call(mcp, "get_offering_commercial", {"key": "acme_it"})
    finally:
        caller_key.reset(token)
    assert "offering_not_found" not in str(refused.value)  # only `detail` is relayed (record 9.7)
    path = "/api/v1/offerings/acme_it/commercial"
    assert sent == [(path, f"Bearer {ACME_KEY}"), (path, f"Bearer {GLOBEX_KEY}")]
    arguments = {t.name: set(t.input_schema.get("properties", {})) for t in asyncio.run(mcp.list_tools())}
    assert not [n for n in TOOLS if any("organization" in a for a in arguments[n])]  # the key alone says who calls
    assert not [a for n in TOOLS for a in arguments[n] if any(w in a for w in ("approv", "overrid", "force"))]  # AC-10


def test_docstrings_and_readme():
    d = {t.name: " ".join(t.description.split()) for t in asyncio.run(build_server(FakeClient()).list_tools())}
    assert "import_key" in d["import_sample_offering"] and "inactive draft" in d["import_sample_offering"]
    assert "catalog_mapping" in d["import_sample_offering"] and "names the items to map" in d["import_sample_offering"]
    assert "exactly one of `sample_key`" in d["import_sample_offering"] and "`blueprint_id`" in d["import_sample_offering"]
    for name in ("list_offering_blueprints", "get_offering_blueprint"):
        assert "no price" in d[name] and "owner" in d[name] and "no tool" in d[name], name
    assert "shared with every organization" in d["list_offering_blueprints"] and "`mine`" in d["list_offering_blueprints"]
    assert "import_sample_offering" in d["get_offering_blueprint"]
    assert all("never attach it to a proposal" in d[n] for n in ("import_sample_offering", "clone_offering"))
    clone_copies = "copies the source's configuration, item prices and billing rate"  # lifecycle.clone; not "no prices"
    assert clone_copies in d["clone_offering"] and "no prices" not in d["clone_offering"]
    assert "expected_revision" in d["update_offering_commercial"] and "409" in d["update_offering_commercial"]
    assert "lists the fields to fix" in d["update_offering_commercial"]
    for name in ("calculate_offering_price", "simulate_offering_margin"):
        assert "never as zero" in d[name] and "saves nothing" in d[name] and "cannot be after today" in d[name]
    assert "is exact" in d["calculate_offering_price"]
    for name in ("list_offering_templates", "calculate_offering_price", "simulate_offering_margin"):
        assert "software_development" in d[name] or "`choices`" in d[name], name
    assert "Templates: managed_services, software_development" in d["list_offering_templates"]
    assert "internal" in d["simulate_offering_margin"] and "403" in d["simulate_offering_margin"]
    assert "internal" in d["list_labor_roles"] and "internal" in d["list_catalog_cost_versions"]
    assert not [n for n in TOOLS if "in the app" in d[n]]  # owner actions are API calls until Plan 2 (record 9.6)
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    assert "It registers 140 tools" in readme and all(f"`{name}`" in readme for name in TOOLS)
    flat_readme = " ".join(readme.split())
    assert f"a clone is an inactive draft that {clone_copies}" in flat_readme and "Imports and clones" not in flat_readme
    assert "A blueprint is a saved starting point" in flat_readme and "have no tool" in flat_readme


MCP_ROUTES_COPY = {  # literal copy of MCP_ROUTES in backend/tests/test_offer_template_mcp_parity.py; change both together
    ("GET", "/offering-templates"), ("GET", "/offering-templates/{commercial_template}"),
    ("GET", "/offering-templates/{commercial_template}/samples"),
    ("GET", "/offering-blueprints"), ("GET", "/offering-blueprints/{blueprint_id}"), ("POST", "/offerings/import-sample"),
    ("POST", "/offerings/{key}/clone"), ("GET", "/offerings/{key}/commercial"),
    ("PUT", "/offerings/{key}/commercial"), ("POST", "/offerings/{key}/commercial/validate"),
    ("GET", "/offerings/{key}/versions"), ("GET", "/offerings/{key}/versions/{number}"),
    ("GET", "/offerings/{key}/discovery-schema"), ("POST", "/offerings/{key}/quote-preview"),
    ("POST", "/offerings/{key}/simulate"), ("GET", "/labor-roles"), ("GET", "/catalog/items/{item_id}/cost-versions"),
}


def test_route_templates_match_the_backend_parity_copy():
    import re
    templates = set()
    for _name, _args, (method, path, _p, _b) in CASES:
        path = path.replace(ITEM, "{item_id}").replace(BLUEPRINT, "{blueprint_id}")
        path = re.sub(r"^/offerings/acme_it", "/offerings/{key}", path)
        path = re.sub(r"^/offering-templates/managed_services", "/offering-templates/{commercial_template}", path)
        path = re.sub(r"/versions/2$", "/versions/{number}", path)
        templates.add((method, path))
    assert templates == MCP_ROUTES_COPY


def test_instructions_cover_commercial_templates():
    from proposer_mcp.server import INSTRUCTIONS

    flat = " ".join(INSTRUCTIONS.split())
    for sentence in (
        'an "offering" is the offer a proposal sells',
        '"Engine offer" is something else: the engine price row chosen with set_engine_offer.',
        "It works only once an owner has enabled it for the organization",
        "the refusal text says what to fix: the config fields, the catalog items to map, or the current revision to "
        "read again.",
        "calculate_offering_price and simulate_offering_margin never save anything",
        "which makes an inactive draft with no prices, or with clone_offering, which makes an inactive draft that "
        "copies the source's configuration, item prices and billing rate.",
        "A blueprint (list_offering_blueprints, get_offering_blueprint) is a saved starting point for a templated "
        "offering: an offering's structure with every price, cost and supplier term removed, private to the "
        "organization that saved it or shared with every organization.",
        "Import one with import_sample_offering and blueprint_id in place of sample_key: the result is the same "
        "inactive draft with no prices.",
        "Saving, renaming, sharing and archiving a blueprint are done by an owner in the Proposer app and have no tool.",
        'Pass a quantity you do not know as unknown ({"value": null, "source": "unknown"}) and never as zero',
        "still shows in list_campaigns as an inactive row: never attach it to a proposal",
        "Publishing, archiving, template activation and cost entry (cost versions, labor roles) are owner actions "
        "made through the Proposer API and are not available through MCP",
        'If these tools answer 404 "Offer templates are not enabled."',
    ):
        assert sentence in flat, sentence
    assert flat.endswith("the agent-config tools are for internal workspaces only.")
