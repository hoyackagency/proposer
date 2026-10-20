"""The two ledger tools are read-only proxies of /llm/status and /llm/usage."""

import asyncio

from proposer_mcp.client import ProposerClient
from proposer_mcp.server import build_server


class FakeClient(ProposerClient):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, object]] = []

    def request(self, method, path, *, params=None, json=None, timeout=None):
        self.calls.append((method, path, params, json))
        return {"ok": True}


def call(mcp, name, args):
    return asyncio.run(mcp.call_tool(name, args))


def test_llm_tools_are_registered() -> None:
    names = {tool.name for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    assert {"get_llm_status", "get_llm_usage"} <= names


def test_get_llm_status_reads_the_status_path() -> None:
    fake = FakeClient()
    call(build_server(fake), "get_llm_status", {})
    assert fake.calls == [("GET", "/llm/status", None, None)]


def test_get_llm_usage_defaults_to_seven_days() -> None:
    fake = FakeClient()
    call(build_server(fake), "get_llm_usage", {})
    assert fake.calls == [("GET", "/llm/usage", {"since": "7d"}, None)]


def test_get_llm_usage_passes_since_and_proposal() -> None:
    fake = FakeClient()
    call(build_server(fake), "get_llm_usage", {"since": "24h", "proposal_id": "abc"})
    assert fake.calls == [("GET", "/llm/usage", {"since": "24h", "proposal_id": "abc"}, None)]


def test_get_llm_status_docstring_explains_the_roles() -> None:
    tools = {tool.name: tool for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    doc = tools["get_llm_status"].description
    assert "roles" in doc and "attested" in doc and "bootstrap.py --check" in doc
