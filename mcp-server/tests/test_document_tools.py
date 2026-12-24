# mcp-server/tests/test_document_tools.py
import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from proposer_mcp.server import build_server

from .test_planning_tools import FakeClient, call, tool_names
from .test_review_tools import http_client, text_of

BLOCKED = {"detail": "export blocked", "check_report": {"format": "pdf", "forced": False, "overridden": [], "findings": [
    {"id": "msa_missing", "severity": "block", "section": "Master Services Agreement", "message": "MSA field 'client_entity_type' has no value", "excerpt": "client_entity_type"},
]}}


def test_document_tools_registered() -> None:
    assert {"generate_document", "check_document"} <= tool_names(build_server(FakeClient()))


def test_generate_document_passes_force() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "generate_document", {"proposal_id": "p1", "format": "pdf"})
    call(mcp, "generate_document", {"proposal_id": "p1", "format": "pdf", "force": True})
    assert fake.calls == [
        ("POST", "/proposals/p1/documents/pdf", None, None),
        ("POST", "/proposals/p1/documents/pdf", {"force": "true"}, None),
    ]


def test_generate_document_can_leave_the_cover_out() -> None:
    fake = FakeClient()
    call(build_server(fake), "generate_document", {"proposal_id": "p1", "format": "pdf", "without_cover": True})
    assert fake.calls == [("POST", "/proposals/p1/documents/pdf", {"without_cover": "true"}, None)]


def test_check_document_proxies_the_dry_run() -> None:
    fake = FakeClient()
    call(build_server(fake), "check_document", {"proposal_id": "p1", "format": "docx"})
    assert fake.calls == [("POST", "/proposals/p1/documents/check", {"format": "docx"}, None)]


def test_blocked_export_error_lists_findings() -> None:
    client = http_client(lambda request: httpx.Response(422, json=BLOCKED))
    with pytest.raises(ToolError) as caught:
        call(build_server(client), "generate_document", {"proposal_id": "p1", "format": "pdf"})
    message = str(caught.value)
    assert "export blocked" in message and "msa_missing" in message and "client_entity_type" in message and "force" in message


def test_document_tool_descriptions_name_the_layout_report() -> None:
    descriptions = {tool.name: tool.description for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    for name in ("generate_document", "check_document"):
        assert "check_report.layout" in descriptions[name] and "placed wording" in descriptions[name], name


def test_check_document_names_the_top_level_layout_key() -> None:
    """The dry-run route returns the check report itself, so the layout block is its top-level `layout` key; only a
    generate_document record nests it under check_report."""
    descriptions = {tool.name: " ".join(tool.description.split()) for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    assert "top-level `layout` key" in descriptions["check_document"]
    assert "check_report.layout in a generate_document record" not in descriptions["check_document"]
    assert "check_report.layout" in descriptions["generate_document"]
