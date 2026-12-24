"""The graphs and the at-a-glance page of one proposal: thin proxies, so assert the HTTP calls they make."""

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from proposer_mcp.client import ProposerClient
from proposer_mcp.server import build_server

PROPOSAL = "11111111-1111-4111-8111-111111111111"
PATH = f"/proposals/{PROPOSAL}/shows"


class FakeClient(ProposerClient):
    base_url = "http://test/api/v1"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, object]] = []

    def request(self, method, path, *, params=None, json=None, timeout=None):
        self.calls.append((method, path, params, json))
        return {"ok": True}


def call(mcp, name, args):
    return asyncio.run(mcp.call_tool(name, {"proposal_id": PROPOSAL, **args}))


def test_the_two_tools_read_and_send_only_graphs_and_the_glance_page():
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "get_proposal_shows", {})
    call(mcp, "set_proposal_shows", {"graphs": ["timeline", "cone_added"]})
    call(mcp, "set_proposal_shows", {"graphs": []})
    call(mcp, "set_proposal_shows", {"include_glance": False})
    assert fake.calls == [
        ("GET", PATH, None, None),
        ("PATCH", PATH, None, {"graphs": ["timeline", "cone_added"]}),
        ("PATCH", PATH, None, {"graphs": []}),
        ("PATCH", PATH, None, {"include_glance": False}),
    ]
    tool = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "set_proposal_shows")
    assert set(tool.input_schema["properties"]) == {"proposal_id", "graphs", "include_glance"}


@pytest.mark.parametrize("args", [{}, {"graphs": ["prices"]}, {"proposal_id": "../settings", "graphs": []}])
def test_an_empty_change_an_unknown_graph_and_path_text_never_reach_the_api(args):
    fake = FakeClient()
    with pytest.raises(ToolError):
        call(build_server(fake), "set_proposal_shows", args)
    assert fake.calls == []
