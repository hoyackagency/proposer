"""Read and review tools for recordings and proposal sources. No tool uploads, starts, cancels or retries a recording."""

import re

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from proposer_mcp.server import INSTRUCTIONS, build_server

from .test_path_injection import recording_client
from .test_planning_tools import FakeClient, call, tool_names

PID = "11111111-1111-4111-8111-111111111111"
SID = "22222222-2222-4222-8222-222222222222"


class SourcesClient(FakeClient):
    def __init__(self, payload):
        super().__init__()
        self.payload = payload

    def request(self, method, path, *, params=None, json=None, timeout=None):
        super().request(method, path, params=params, json=json, timeout=timeout)
        return self.payload


def unwrap(result):
    import json
    content = result[0] if isinstance(result, tuple) else result
    blocks = [json.loads(block.text) for block in content]
    return blocks if len(blocks) != 1 else blocks[0]


def test_source_tools_are_registered() -> None:
    assert {"list_recordings", "list_sources", "add_note_source", "review_source", "get_definition_preview",
            "create_definition_snapshot"} <= tool_names(build_server(FakeClient()))


def test_tools_proxy_the_routes() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "list_recordings", {"proposal_id": PID})
    call(mcp, "list_sources", {"proposal_id": PID})
    call(mcp, "review_source", {"proposal_id": PID, "source_id": SID, "reviewed": True, "selected": True})
    call(mcp, "review_source", {"proposal_id": PID, "source_id": SID, "archived": True})
    call(mcp, "get_definition_preview", {"proposal_id": PID})
    call(mcp, "create_definition_snapshot", {"proposal_id": PID, "expected_hash": "abc"})
    assert fake.calls == [
        ("GET", f"/proposals/{PID}/recordings", None, None),
        ("GET", f"/proposals/{PID}/sources", None, None),
        ("PATCH", f"/proposals/{PID}/sources/{SID}", None, {"reviewed": True, "selected": True}),
        ("PATCH", f"/proposals/{PID}/sources/{SID}", None, {"archived": True}),
        ("GET", f"/proposals/{PID}/definition", None, None),
        ("POST", f"/proposals/{PID}/definition/snapshots", None, {"expected_hash": "abc"}),
    ]


def test_add_note_source_posts_the_note() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "add_note_source", {"proposal_id": PID, "title": "SOW", "text": "Build a portal."})
    call(mcp, "add_note_source", {"proposal_id": PID, "title": "SOW v2", "text": "Build a portal and an API.",
                                  "supersedes_id": SID, "selected": False})
    assert fake.calls == [
        ("POST", f"/proposals/{PID}/sources/notes", None, {"title": "SOW", "text": "Build a portal."}),
        ("POST", f"/proposals/{PID}/sources/notes", None,
         {"title": "SOW v2", "text": "Build a portal and an API.", "supersedes_id": SID, "selected": False}),
    ]


def test_add_note_source_requires_title_and_text() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    for args in ({"proposal_id": PID, "text": "t"}, {"proposal_id": PID, "title": "t"}):
        with pytest.raises(ToolError):
            call(mcp, "add_note_source", args)
    assert fake.calls == []


def test_list_sources_truncates_text_and_flags_it() -> None:
    long, short = "x" * 5000, "short"
    rows = [{"id": "a", "title": "T", "text": long, "chars": 5000}, {"id": "b", "title": "U", "text": short, "chars": 5}]
    out = unwrap(call(build_server(SourcesClient(rows)), "list_sources", {"proposal_id": PID}))
    rows_out = out
    assert len(rows_out[0]["text"]) == 2000 and rows_out[0]["chars"] == 5000 and rows_out[0]["text_truncated"] is True
    assert rows_out[1]["text"] == short and rows_out[1]["text_truncated"] is False


def test_definition_preview_returns_the_full_text() -> None:
    payload = {"text": "y" * 9000, "manifest": [], "definition_hash": "h", "chars": 9000}
    out = unwrap(call(build_server(SourcesClient(payload)), "get_definition_preview", {"proposal_id": PID}))
    assert len(out["text"]) == 9000 and out["definition_hash"] == "h"


def test_no_upload_start_cancel_retry_tools() -> None:
    names = tool_names(build_server(FakeClient()))
    for forbidden in ("upload_recording", "start_recording", "cancel_recording", "retry_recording",
                      "reconcile_recording", "import_recording", "add_recording", "create_recording"):
        assert forbidden not in names
    assert not [n for n in names if "recording" in n and n != "list_recordings"]


def test_instructions_describe_the_source_flow() -> None:
    flat = " ".join(INSTRUCTIONS.split())
    assert "list_recordings" in flat and "create_definition_snapshot" in flat and "definition_snapshot_id" in flat
    assert re.search(r"uploaded and started only by the owner", flat)


@pytest.mark.parametrize("bad", ["x?y=1", "../a", "a#b", "not-a-uuid"])
def test_path_arguments_must_be_uuids(bad) -> None:
    client, sent = recording_client()
    mcp = build_server(client)
    for name, args in (("list_recordings", {"proposal_id": bad}), ("list_sources", {"proposal_id": bad}),
                       ("get_definition_preview", {"proposal_id": bad}),
                       ("review_source", {"proposal_id": PID, "source_id": bad, "reviewed": True}),
                       ("add_note_source", {"proposal_id": bad, "title": "t", "text": "x"}),
                       ("add_note_source", {"proposal_id": PID, "title": "t", "text": "x", "supersedes_id": bad}),
                       ("create_definition_snapshot", {"proposal_id": bad, "expected_hash": "h"})):
        with pytest.raises(ToolError):
            call(mcp, name, args)
    assert sent == []
