"""Catalog, offering-item and quote tools are thin proxies: assert the HTTP calls they make."""

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from proposer_mcp.client import ProposerClient
from proposer_mcp.server import build_server

PROPOSAL = "11111111-1111-4111-8111-111111111111"
LINE = "22222222-2222-4222-8222-222222222222"
ITEM = "33333333-3333-4333-8333-333333333333"

TOOLS = {
    "list_catalog_items", "create_catalog_item", "update_catalog_item", "delete_catalog_item",
    "list_offering_items", "set_offering_item", "remove_offering_item",
    "get_quote", "add_quote_line", "update_quote_line", "delete_quote_line", "set_quote_terms",
    "apply_offering_items", "freeze_quote", "list_quote_versions",
}


class FakeClient(ProposerClient):
    base_url = "http://test/api/v1"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, object]] = []

    def request(self, method, path, *, params=None, json=None, timeout=None):
        self.calls.append((method, path, params, json))
        return [{"id": "x"}] if method == "GET" and path == "/catalog/items" else {"ok": True}


def call(mcp, name, args):
    return asyncio.run(mcp.call_tool(name, args))


def test_all_fifteen_tools_are_registered():
    names = {t.name for t in asyncio.run(build_server(FakeClient()).list_tools())}
    assert TOOLS <= names and len(TOOLS) == 15


def test_catalog_tools_proxy_paths():
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "list_catalog_items", {})
    call(mcp, "list_catalog_items", {"kind": "usage", "q": "seat"})
    call(mcp, "create_catalog_item", {"name": "Managed", "kind": "recurring_service", "billing": "monthly",
                                      "unit_price": 500, "unit_cost": 200})
    call(mcp, "update_catalog_item", {"item_id": ITEM, "unit_price": 450, "active": False})
    call(mcp, "delete_catalog_item", {"item_id": ITEM})
    assert fake.calls == [
        ("GET", "/catalog/items", None, None),
        ("GET", "/catalog/items", {"kind": "usage", "q": "seat"}, None),
        ("POST", "/catalog/items", None, {"name": "Managed", "kind": "recurring_service", "billing": "monthly",
                                          "unit_price": 500, "unit_cost": 200}),
        ("PATCH", f"/catalog/items/{ITEM}", None, {"unit_price": 450, "active": False}),
        ("DELETE", f"/catalog/items/{ITEM}", None, None),
    ]


def test_list_catalog_items_include_inactive_returns_active_and_inactive():
    """The API's active filter is an equality, so both sets take two calls."""
    fake = FakeClient()
    mcp = build_server(fake)
    result = call(mcp, "list_catalog_items", {"include_inactive": True, "kind": "usage"})
    assert fake.calls == [
        ("GET", "/catalog/items", {"kind": "usage", "active": "true"}, None),
        ("GET", "/catalog/items", {"kind": "usage", "active": "false"}, None),
    ]
    assert "x" in str(result)


def test_offering_item_tools_proxy_paths():
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "list_offering_items", {"key": "managed_devops"})
    call(mcp, "set_offering_item", {"key": "managed_devops", "item_id": ITEM})
    call(mcp, "set_offering_item", {"key": "managed_devops", "item_id": ITEM, "quantity": 2, "requirement": "optional",
                                    "scope_note": "n", "unit_price": 10, "term_months": 6})
    call(mcp, "remove_offering_item", {"key": "managed_devops", "item_id": ITEM})
    assert fake.calls == [
        ("GET", "/offerings/managed_devops/items", None, None),
        ("PUT", f"/offerings/managed_devops/items/{ITEM}", None,
         {"item_id": ITEM, "quantity": 1, "requirement": "required", "scope_note": ""}),
        ("PUT", f"/offerings/managed_devops/items/{ITEM}", None,
         {"item_id": ITEM, "quantity": 2, "requirement": "optional", "scope_note": "n", "unit_price": 10,
          "term_months": 6}),
        ("DELETE", f"/offerings/managed_devops/items/{ITEM}", None, None),
    ]


def test_quote_tools_proxy_paths():
    fake = FakeClient()
    mcp = build_server(fake)
    base = f"/proposals/{PROPOSAL}/quote"
    call(mcp, "get_quote", {"proposal_id": PROPOSAL})
    call(mcp, "add_quote_line", {"proposal_id": PROPOSAL, "scope_ref": "Hosting", "item_id": ITEM, "quantity": 3})
    call(mcp, "add_quote_line", {"proposal_id": PROPOSAL, "scope_ref": "Router", "name": "Router",
                                 "kind": "physical_good", "billing": "one_time", "unit_price": 99, "unit_cost": 60,
                                 "taxable": True, "optional": True})
    call(mcp, "update_quote_line", {"proposal_id": PROPOSAL, "line_id": LINE, "quantity": 4})
    call(mcp, "delete_quote_line", {"proposal_id": PROPOSAL, "line_id": LINE})
    call(mcp, "set_quote_terms", {"proposal_id": PROPOSAL})
    call(mcp, "set_quote_terms", {"proposal_id": PROPOSAL, "term_months": 24, "renewal": "end",
                                  "deposit_basis": "recurring_periods", "deposit_period": "quarter"})
    call(mcp, "apply_offering_items", {"proposal_id": PROPOSAL})
    call(mcp, "freeze_quote", {"proposal_id": PROPOSAL})
    call(mcp, "freeze_quote", {"proposal_id": PROPOSAL, "reason": "sent"})
    call(mcp, "list_quote_versions", {"proposal_id": PROPOSAL})
    assert fake.calls == [
        ("GET", base, None, None),
        ("POST", f"{base}/lines", None, {"scope_ref": "Hosting", "item_id": ITEM, "quantity": 3, "optional": False}),
        ("POST", f"{base}/lines", None, {"scope_ref": "Router", "name": "Router", "kind": "physical_good",
                                         "billing": "one_time", "unit_price": 99, "unit_cost": 60, "taxable": True,
                                         "quantity": 1, "optional": True}),
        ("PATCH", f"{base}/lines/{LINE}", None, {"quantity": 4}),
        ("DELETE", f"{base}/lines/{LINE}", None, None),
        ("PUT", f"{base}/terms", None, {"term_months": 12, "renewal": "renew", "deposit_basis": "labor_only"}),
        ("PUT", f"{base}/terms", None, {"term_months": 24, "renewal": "end", "deposit_basis": "recurring_periods",
                                        "deposit_period": "quarter"}),
        ("POST", f"{base}/apply-offering", None, None),
        ("POST", f"{base}/versions", None, {"reason": "manual"}),
        ("POST", f"{base}/versions", None, {"reason": "sent"}),
        ("GET", f"{base}/versions", None, None),
    ]


def test_update_quote_line_sends_only_what_was_given():
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "update_quote_line", {"proposal_id": PROPOSAL, "line_id": LINE, "unit_cost": 5, "optional": False})
    assert fake.calls[0][3] == {"unit_cost": 5, "optional": False}


def test_add_quote_line_requires_scope_ref():
    fake = FakeClient()
    with pytest.raises(ToolError, match="scope_ref"):
        call(build_server(fake), "add_quote_line", {"proposal_id": PROPOSAL, "item_id": ITEM})
    assert fake.calls == []


@pytest.mark.parametrize("bad", [f"{PROPOSAL}/x?", f"{PROPOSAL}#", "p1", "../x", ""])
def test_quote_tools_take_only_uuids_in_paths(bad):
    fake = FakeClient()
    mcp = build_server(fake)
    with pytest.raises(ToolError, match="proposal_id"):
        call(mcp, "get_quote", {"proposal_id": bad})
    with pytest.raises(ToolError, match="line_id"):
        call(mcp, "delete_quote_line", {"proposal_id": PROPOSAL, "line_id": bad})
    with pytest.raises(ToolError, match="item_id"):
        call(mcp, "delete_catalog_item", {"item_id": bad})
    with pytest.raises(ToolError, match="key"):
        call(mcp, "list_offering_items", {"key": f"{bad}/x?" if bad else "../"})
    assert fake.calls == []


def test_docstrings_reach_the_agent():
    tools = {t.name: t.description for t in asyncio.run(build_server(FakeClient()).list_tools())}
    assert all(tools[name].strip() for name in TOOLS)
    for word in ("scope_ref", "required", "never"):
        assert word in tools["add_quote_line"]
    for basis in ("labor_only", "one_time_percent", "contract_value_percent", "recurring_periods", "deposit_period"):
        assert basis in tools["set_quote_terms"]
    assert "read-only labor lines" in tools["get_quote"]
    assert "review" in tools["update_quote_line"] and "internal" in tools["create_catalog_item"]


def test_instructions_say_quote_edits_wait_for_the_review() -> None:
    from proposer_mcp.server import INSTRUCTIONS

    flat = " ".join(INSTRUCTIONS.split())
    assert ("Editing quote lines never starts another review; while the automatic review is running, line and terms "
            "changes are refused (409), so wait until get_review_status is terminal.") in flat
    assert "do not restart the review" not in flat
