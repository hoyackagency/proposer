"""Layout tools are thin proxies: prepare_layout queues the kit, get_layout_status reads it; the server text tells the
agent the export never waits for the kit and to show the placed wording to the owner."""

import asyncio

from proposer_mcp.server import INSTRUCTIONS, build_server

from .test_planning_tools import FakeClient, call, tool_names


def test_prepare_layout_and_status_tools() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    assert {"prepare_layout", "get_layout_status"} <= tool_names(mcp)
    call(mcp, "prepare_layout", {"proposal_id": "p1"})
    call(mcp, "get_layout_status", {"proposal_id": "p1"})
    assert fake.calls == [("POST", "/proposals/p1/layout/prepare", None, None), ("GET", "/proposals/p1/layout", None, None)]
    assert fake.timeouts == [None, None]  # a 202 and a read: the client default applies, not WRITE_TIMEOUT_SECONDS
    descriptions = {tool.name: " ".join(tool.description.split()) for tool in asyncio.run(mcp.list_tools())}
    for phrase in ("202", "never waits", "ready", "failed", "409"):
        assert phrase in descriptions["prepare_layout"], phrase
    for phrase in ("state", "counts", "declined", "ready", "stale", "failed", "absent", "running"):
        assert phrase in descriptions["get_layout_status"], phrase
    text = " ".join(INSTRUCTIONS.split())
    assert "prepare_layout" in text and "get_layout_status" in text
    assert "placed wording" in text and "export never waits" in text

    assert "also when automatic review is off" in text and "when the engine offer changes" in text
    assert "also when automatic review is off" in descriptions["prepare_layout"]
    assert "when the engine offer changes" in descriptions["prepare_layout"]
