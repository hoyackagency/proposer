# mcp-server/tests/test_write_timeouts.py
"""Writes wait past the server's 20-minute write budget, and a write that times out is still running, not lost."""

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from proposer_mcp.client import ProposerClient
from proposer_mcp.server import build_server

from .test_planning_tools import FakeClient, call

STILL_RUNNING = "The write is still running on the server; poll get_review_status / get_latest_draft instead of retrying."
WRITES = {
    "write_proposal_from_input": ({"proposal_id": "p1", "input_text": "notes"}, "/proposals/p1/agents/write-from-input"),
    "write_proposal": ({"proposal_id": "p1"}, "/proposals/p1/agents/write-proposal"),
    "regenerate_section": ({"proposal_id": "p1", "section_key": "pricing"}, "/proposals/p1/agents/draft/regenerate-section"),
}


def failing_client(error: type[httpx.TransportError]) -> tuple[ProposerClient, list[httpx.Request]]:
    """A real ProposerClient (default timeout 600 s) whose every request fails with error after it is recorded."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise error("timed out", request=request)

    client = ProposerClient(base_url="http://proposer.test", timeout=600)
    client._client = httpx.Client(base_url=client.base_url, timeout=600, transport=httpx.MockTransport(handler))
    return client, sent


def test_the_writer_tools_pass_the_write_timeout_and_other_tools_keep_the_default() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    for name, (args, _) in WRITES.items():
        call(mcp, name, args)
    call(mcp, "get_latest_draft", {"proposal_id": "p1"})
    call(mcp, "update_draft", {"proposal_id": "p1", "pricing": "x"})
    call(mcp, "run_cross_examination", {"proposal_id": "p1"})
    call(mcp, "run_engines", {"proposal_id": "p1", "inputs": {}})
    assert [path for _, path, _, _ in fake.calls[:3]] == [path for _, path in WRITES.values()]
    assert fake.timeouts == [1800, 1800, 1800, None, None, None, None]


@pytest.mark.parametrize("name", WRITES)
def test_a_write_that_times_out_is_reported_as_still_running(name) -> None:
    client, sent = failing_client(httpx.ReadTimeout)
    args, path = WRITES[name]
    with pytest.raises(ToolError) as raised:
        call(build_server(client), name, args)
    message = str(raised.value)
    assert f"POST {path} did not answer within 1800 seconds." in message and STILL_RUNNING in message
    assert "Is the backend running?" not in message
    assert len(sent) == 1 and sent[0].extensions["timeout"]["read"] == 1800


def test_a_write_that_never_reached_the_server_is_not_reported_as_running() -> None:
    client, sent = failing_client(httpx.ConnectTimeout)
    with pytest.raises(ToolError) as raised:
        call(build_server(client), "write_proposal", {"proposal_id": "p1"})
    assert "Could not reach the Proposer API" in str(raised.value) and STILL_RUNNING not in str(raised.value)


def test_other_tools_keep_the_default_timeout_and_message() -> None:
    client, sent = failing_client(httpx.ReadTimeout)
    with pytest.raises(ToolError) as raised:
        call(build_server(client), "get_latest_draft", {"proposal_id": "p1"})
    assert "Could not reach the Proposer API" in str(raised.value) and STILL_RUNNING not in str(raised.value)
    assert sent[0].extensions["timeout"]["read"] == 600
