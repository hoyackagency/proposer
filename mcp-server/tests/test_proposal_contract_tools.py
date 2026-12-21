"""Per-bid contract tools (phase 13, FB-33): thin proxies, so assert the HTTP calls they make."""

import asyncio

from proposer_mcp.client import ProposerClient
from proposer_mcp.server import build_server


class FakeClient(ProposerClient):
    base_url = "http://test/api/v1"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, object]] = []

    def request(self, method, path, *, params=None, json=None, timeout=None):
        self.calls.append((method, path, params, json))
        return {"ok": True}


def call(mcp, name, args):
    return asyncio.run(mcp.call_tool(name, args))


def test_create_and_update_proposal_send_contract_ids_only_when_given():
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "create_proposal", {"client_id": "c1", "title": "T", "contract_ids": ["k1", "k2"]})
    call(mcp, "create_proposal", {"client_id": "c1", "title": "T"})
    call(mcp, "update_proposal", {"proposal_id": "p1", "contract_ids": []})
    call(mcp, "update_proposal", {"proposal_id": "p1", "title": "N"})
    assert fake.calls[0][:2] == ("POST", "/proposals") and fake.calls[0][3]["contract_ids"] == ["k1", "k2"]
    assert "contract_ids" not in fake.calls[1][3]
    assert fake.calls[2] == ("PATCH", "/proposals/p1", None, {"contract_ids": []})
    assert fake.calls[3] == ("PATCH", "/proposals/p1", None, {"title": "N"})


def test_get_and_set_proposal_contracts():
    fake = FakeClient()
    mcp = build_server(fake)
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert {"get_proposal_contracts", "set_proposal_contracts"} <= names
    call(mcp, "get_proposal_contracts", {"proposal_id": "p1"})
    call(mcp, "set_proposal_contracts", {"proposal_id": "p1", "contract_ids": ["k2", "k1"]})
    call(mcp, "set_proposal_contracts", {"proposal_id": "p1", "contract_ids": ["k1"], "refresh_contract_ids": ["k1"]})
    assert fake.calls == [
        ("GET", "/proposals/p1/contracts", None, None),
        ("PUT", "/proposals/p1/contracts", None, {"contract_ids": ["k2", "k1"], "refresh": []}),
        ("PUT", "/proposals/p1/contracts", None, {"contract_ids": ["k1"], "refresh": ["k1"]}),
    ]


def test_offering_tools_pass_default_contract_ids_when_given():
    fake = FakeClient()
    mcp = build_server(fake)
    profile = {"key": "privacy"}
    call(mcp, "create_offering", {"name": "Privacy", "profile": profile, "default_contract_ids": ["k3"]})
    call(mcp, "create_offering", {"name": "Plain", "profile": {"key": "plain"}})
    call(mcp, "update_offering", {"key": "privacy", "default_contract_ids": []})
    assert fake.calls[0][3] == {"name": "Privacy", "profile": profile, "default_contract_ids": ["k3"]}
    assert "default_contract_ids" not in fake.calls[1][3]
    assert fake.calls[2] == ("PATCH", "/offerings/privacy", None, {"default_contract_ids": []})


def test_offering_can_resume_workspace_contract_defaults():
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "update_offering", {"key": "privacy", "inherit_workspace_contracts": True})
    call(mcp, "update_offering", {"key": "privacy", "name": "New name"})
    assert fake.calls == [
        ("PATCH", "/offerings/privacy", None, {"default_contract_ids": None}),
        ("PATCH", "/offerings/privacy", None, {"name": "New name"}),
    ]
