"""Offering tools are thin proxies: assert the HTTP calls they make."""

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


PROFILE = {"key": "data_pipelines", "match_criteria": {"include_signals": ["etl"]}}


def test_offering_tools_proxy_paths():
    fake = FakeClient()
    mcp = build_server(fake)
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert {"list_offerings", "get_offering", "create_offering", "update_offering"} <= names

    call(mcp, "list_offerings", {})
    call(mcp, "list_offerings", {"include_inactive": True})
    call(mcp, "get_offering", {"key": "data_pipelines"})
    call(mcp, "create_offering", {"name": "Data Pipelines", "profile": PROFILE, "description": "d"})
    call(mcp, "update_offering", {"key": "data_pipelines", "is_active": False})
    call(mcp, "update_offering", {"key": "data_pipelines", "profile": PROFILE, "name": "N"})

    assert fake.calls == [
        ("GET", "/offerings", None, None),
        ("GET", "/offerings", {"include_inactive": "true"}, None),
        ("GET", "/offerings/data_pipelines", None, None),
        ("POST", "/offerings", None, {"name": "Data Pipelines", "description": "d", "profile": PROFILE}),
        ("PATCH", "/offerings/data_pipelines", None, {"is_active": False}),
        ("PATCH", "/offerings/data_pipelines", None, {"name": "N", "profile": PROFILE}),
    ]
