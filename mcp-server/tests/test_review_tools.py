"""Review tools are thin read-only proxies, and the server tells the agent about the one-pass review."""

import asyncio
import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from proposer_mcp.client import ProposerClient
from proposer_mcp.server import INSTRUCTIONS, build_server

from .test_planning_tools import FakeClient, call, tool_names

BASE = "http://proposer.test/api/v1"
IN_PROGRESS = "Automatic review in progress; the finalized draft will be ready shortly."


def http_client(handler) -> ProposerClient:
    """A real ProposerClient whose HTTP calls go to handler instead of the network."""
    client = ProposerClient(base_url=BASE, timeout=5)
    client._client = httpx.Client(base_url=client.base_url, transport=httpx.MockTransport(handler))
    return client


def text_of(result) -> str:
    content = result[0] if isinstance(result, tuple) else result
    return "".join(block.text for block in content)


def test_review_tools_are_registered() -> None:
    names = tool_names(build_server(FakeClient()))
    assert {"get_review_status", "get_review_report", "answer_review_cluster", "apply_review_answers"} <= names
    assert not {name for name in names if ("retry" in name and name != "retry_cover") or "start_review" in name}


def test_get_review_status_proxies_the_automatic_review_endpoint() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "get_review_status", {"proposal_id": "p1"})
    call(mcp, "get_review_status", {"proposal_id": "p1", "run_id": "r2"})
    assert fake.calls == [
        ("GET", "/proposals/p1/automatic-review", {}, None),
        ("GET", "/proposals/p1/automatic-review", {"run_id": "r2"}, None),
    ]


class MarkdownClient(FakeClient):
    def request(self, method, path, *, params=None, json=None):
        self.calls.append((method, path, params, json))
        return "# Adversarial review\n"


def test_get_review_report_proxies_the_panel_report() -> None:
    fake = MarkdownClient()
    result = call(build_server(fake), "get_review_report", {"proposal_id": "p1", "panel_id": "panel-9"})
    assert fake.calls == [("GET", "/proposals/p1/adversarial-reviews/panel-9/report", None, None)]
    assert text_of(result) == "# Adversarial review\n"


def test_status_and_markdown_report_round_trip_over_http() -> None:
    status = {
        "status": "completed", "terminal": True, "panel_id": "panel-9", "verdict": "BLOCKED", "score": 61,
        "revision_status": "applied", "revision_run_id": "r3", "finalized_run_id": "r3",
        "finalized_is_current": True,
        "decisions": {"applied": 4, "declined_outside_offer": 1, "owner_needed": 1, "not_sent": 0},
        "owner_needed": [{"stable_key": "k1", "severity": "high", "summary": "s", "rationale": "r"}],
    }
    report = "# Adversarial review — BLOCKED\n\n## Master revision\nApplied: 4\n"
    seen: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/automatic-review"):
            return httpx.Response(200, json=status)
        return httpx.Response(200, text=report, headers={"content-type": "text/plain; charset=utf-8"})

    mcp = build_server(http_client(handler))
    assert json.loads(text_of(call(mcp, "get_review_status", {"proposal_id": "p1", "run_id": "r2"}))) == status
    assert text_of(call(mcp, "get_review_report", {"proposal_id": "p1", "panel_id": "panel-9"})) == report
    assert seen == [
        ("GET", "/api/v1/proposals/p1/automatic-review", {"run_id": "r2"}),
        ("GET", "/api/v1/proposals/p1/adversarial-reviews/panel-9/report", {}),
    ]


def test_generate_document_surfaces_the_in_progress_409() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": IN_PROGRESS})

    with pytest.raises(ToolError) as excinfo:
        call(build_server(http_client(handler)), "generate_document", {"proposal_id": "p1", "format": "pdf"})
    assert "409" in str(excinfo.value) and IN_PROGRESS in str(excinfo.value)


def test_instructions_and_docstrings_describe_the_one_pass_review() -> None:
    mcp = build_server(FakeClient())
    assert mcp.instructions == INSTRUCTIONS
    for phrase in (
        "one master revision",
        "There is no second review",
        "get_review_status",
        "get_review_report",
        "terminal",
        "get_latest_draft returns the finalized draft",
        "do not trigger another review",
        "409",
    ):
        assert phrase in INSTRUCTIONS, phrase
    descriptions = {tool.name: tool.description for tool in asyncio.run(mcp.list_tools())}
    for name in ("write_proposal", "write_proposal_from_input", "get_latest_draft", "generate_document", "update_draft"):
        assert "get_review_status" in descriptions[name], name
    assert "409" in descriptions["generate_document"]
    assert "another review" in descriptions["update_draft"]


def test_instructions_and_status_docstring_cover_queue_disabled_budget_and_manual_restart() -> None:
    mcp = build_server(FakeClient())
    descriptions = {tool.name: tool.description for tool in asyncio.run(mcp.list_tools())}
    status_doc = descriptions["get_review_status"]
    for raw in (INSTRUCTIONS, status_doc):
        text = " ".join(raw.split())
        # The duration estimate starts when the panel starts; waiting behind other panels is extra.
        assert "not counting time queued behind other reviews" in text
        # Drafts written while automatic review is off are settled as disabled and never reviewed later.
        assert "never reviewed later" in text
        assert "start a review manually" in text
        # The panel time budget counts from when the worker starts the panel, and so does the time to give up.
        assert "time budget counts from when the panel starts" in text
        assert "100 minutes after the status first showed running" in text
        # A panel with zero valid reviews leaves the draft unreviewed; it may be started again.
        assert "no valid reviews" in text
        assert "started again manually" in text


def test_status_docstring_and_instructions_ask_the_owner_to_read_new_wording() -> None:
    """Round 5 (T6): authored_count > 0 means the writer authored new wording the owner reads."""
    mcp = build_server(FakeClient())
    descriptions = {tool.name: tool.description for tool in asyncio.run(mcp.list_tools())}
    for raw in (INSTRUCTIONS, descriptions["get_review_status"]):
        text = " ".join(raw.split())
        assert "authored_count" in text
        assert "read the new wording before sending" in text
    report_doc = " ".join(descriptions["get_review_report"].split())
    assert "New wording to check before sending" in report_doc


def test_status_docstring_explains_commitment_flags() -> None:
    """Round 7: commitment_flags counts the writer's sentences the commitment auditor removed."""
    mcp = build_server(FakeClient())
    descriptions = {tool.name: tool.description for tool in asyncio.run(mcp.list_tools())}
    text = " ".join(descriptions["get_review_status"].split())
    assert "commitment_flags" in text
    assert "commitment auditor" in text
    assert "commitment audit unavailable" in text


def test_answer_and_apply_tools_post_the_review_answer_routes() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "answer_review_cluster", {"proposal_id": "p1", "panel_id": "pan", "cluster_key": "c1", "answer": "We hold SOC 2."})
    call(mcp, "answer_review_cluster", {"proposal_id": "p1", "panel_id": "pan", "cluster_key": "c1", "answer": ""})
    call(mcp, "apply_review_answers", {"proposal_id": "p1", "panel_id": "pan"})
    assert fake.calls == [
        ("POST", "/proposals/p1/adversarial-reviews/pan/clusters/c1/answer", None, {"answer": "We hold SOC 2."}),
        ("POST", "/proposals/p1/adversarial-reviews/pan/clusters/c1/answer", None, {"answer": ""}),
        ("POST", "/proposals/p1/adversarial-reviews/pan/answers/apply", None, None),
    ]


def test_apply_review_answers_surfaces_409_detail() -> None:
    detail = "No new owner answers to apply."

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": detail})

    with pytest.raises(ToolError) as excinfo:
        call(build_server(http_client(handler)), "apply_review_answers", {"proposal_id": "p1", "panel_id": "pan"})
    assert "409" in str(excinfo.value) and detail in str(excinfo.value)


def test_answer_tools_docstrings_and_instructions_describe_the_answer_pass() -> None:
    mcp = build_server(FakeClient())
    descriptions = {tool.name: " ".join(tool.description.split()) for tool in asyncio.run(mcp.list_tools())}
    for name in ("answer_review_cluster", "apply_review_answers", "get_review_status"):
        for phrase in ("never starts another review", "cluster_key", "answer_status"):
            assert phrase in descriptions[name], (name, phrase)
    for phrase in ("PASS", "CONCERNS", "BLOCKED", "answers", "last_pass"):
        assert phrase in descriptions["get_review_status"], phrase
    assert "apply_review_answers" in " ".join(INSTRUCTIONS.split())
    for name in ("update_draft", "regenerate_section"):
        assert "owner-answer pass is running" in descriptions[name], name
