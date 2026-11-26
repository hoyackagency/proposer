"""Client tools carry the deal source and the legal-gap filter (spec 2026-10-18-ws17)."""
import asyncio

from proposer_mcp.server import build_server

from .test_planning_tools import FakeClient, call


def test_create_client_sends_source_fields() -> None:
    fake = FakeClient()
    call(build_server(fake), "create_client", {"company_name": "Acme", "source": "upwork", "source_id": "~0212"})
    method, path, _params, body = fake.calls[-1]
    assert (method, path) == ("POST", "/clients") and body["source"] == "upwork" and body["source_id"] == "~0212"


def test_update_client_omits_unset_source() -> None:
    fake = FakeClient()
    call(build_server(fake), "update_client", {"client_id": "c1", "source_id": "HS-42"})
    _m, _p, _params, body = fake.calls[-1]
    assert body == {"source_id": "HS-42"}


def test_list_filters_pass_through() -> None:
    fake = FakeClient()
    server = build_server(fake)
    call(server, "list_clients", {"legal_fields": "incomplete"})
    assert fake.calls[-1][1:3] == ("/clients", {"legal_fields": "incomplete", "limit": 25, "offset": 0})
    call(server, "list_proposals", {"client_id": "11111111-1111-4111-8111-111111111111"})
    assert fake.calls[-1][1:3] == (
        "/proposals", {"client_id": "11111111-1111-4111-8111-111111111111", "limit": 25, "offset": 0})
    call(server, "list_clients", {})
    assert fake.calls[-1][2] == {"limit": 25, "offset": 0}


def test_list_tools_page_and_search() -> None:
    fake = FakeClient()
    server = build_server(fake)
    call(server, "list_proposals", {"q": "portal", "limit": 2, "offset": 4})
    assert fake.calls[-1][2] == {"q": "portal", "limit": 2, "offset": 4}
    call(server, "list_clients", {"limit": 5000})
    assert fake.calls[-1][2] == {"limit": 200, "offset": 0}


CLIENT = "33333333-3333-4333-8333-333333333333"


def test_delete_client_proxies_to_the_delete_route() -> None:
    fake = FakeClient()
    call(build_server(fake), "delete_client", {"client_id": CLIENT})
    assert fake.calls[-1][:2] == ("DELETE", f"/clients/{CLIENT}")


def test_delete_client_description_warns() -> None:
    tool = next(t for t in asyncio.run(build_server(FakeClient()).list_tools()) if t.name == "delete_client")
    assert "cannot be undone" in tool.description and "proposals exist" in tool.description


def test_create_client_sends_no_rate_by_default() -> None:
    fake = FakeClient()
    call(build_server(fake), "create_client", {"company_name": "Acme"})
    assert "billing_rate" not in fake.calls[-1][3]


def test_create_client_docstring_names_no_default_rate() -> None:
    tool = next(t for t in asyncio.run(build_server(FakeClient()).list_tools()) if t.name == "create_client")
    assert "125" not in tool.description and "organization default" in tool.description
