"""The write tools queue a background job and return at once; get_write_job reads its status."""

from proposer_mcp.server import build_server

from .test_planning_tools import FakeClient, call, tool_names

JOB = {"id": "j1", "proposal_id": "p1", "kind": "write_from_input", "status": "queued"}


class JobClient(FakeClient):
    def request(self, method, path, *, params=None, json=None, timeout=None):
        super().request(method, path, params=params, json=json, timeout=timeout)
        return dict(JOB)


def test_write_tool_returns_job_without_blocking() -> None:
    fake = JobClient()
    mcp = build_server(fake)
    out_a = call(mcp, "write_proposal_from_input", {"proposal_id": "p1", "input_text": "notes"})
    out_b = call(mcp, "write_proposal", {"proposal_id": "p1"})
    assert fake.calls[0][:3] == ("POST", "/proposals/p1/agents/write-from-input", {"background": "true"})
    assert fake.calls[1][:3] == ("POST", "/proposals/p1/agents/write-proposal", {"background": "true"})
    assert fake.timeouts == [None, None]  # no long wait: the call returns a job
    for out in (out_a, out_b):
        text = str(out)
        assert "j1" in text and "queued" in text and "get_write_job" in text and "get_review_status" in text


def test_get_write_job() -> None:
    fake = JobClient()
    mcp = build_server(fake)
    assert "get_write_job" in tool_names(mcp)
    call(mcp, "get_write_job", {"proposal_id": "p1", "job_id": "j1"})
    assert fake.calls[0][:2] == ("GET", "/proposals/p1/agents/write-jobs/j1")


def test_a_failed_write_says_what_to_do() -> None:
    """On failed: report the error, do not poll get_review_status, resubmit only after fixing the cause."""
    import asyncio

    from proposer_mcp.server import INSTRUCTIONS

    mcp = build_server(JobClient())
    tools = asyncio.run(mcp.list_tools())
    doc = next(tool.description for tool in tools if tool.name == "get_write_job")
    for text in (doc, INSTRUCTIONS):
        flat = " ".join(text.split())
        assert "If status is failed, report error to the owner" in flat
        assert "do not poll get_review_status" in flat
        assert "submit the write again only after fixing the cause" in flat


def test_a_held_write_says_what_to_do() -> None:
    """N2: held set means a model switch is pending; tell the owner and do not resubmit."""
    import asyncio

    from proposer_mcp.server import INSTRUCTIONS

    mcp = build_server(JobClient())
    tools = asyncio.run(mcp.list_tools())
    doc = next(tool.description for tool in tools if tool.name == "get_write_job")
    for text in (doc, INSTRUCTIONS):
        flat = " ".join(text.split())
        assert "If held is set, a model switch is pending" in flat
        assert "tell the owner, and do not resubmit" in flat


def test_a_402_is_shown_as_its_message_and_code() -> None:
    """A write past the plan's limit (402) reads as the backend's message and code, not a Python dict."""
    import httpx
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError

    from .test_review_tools import http_client

    message = "This organization has no plan that includes proposals. Choose a plan to write one."

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"detail": {"code": "plan_required", "message": message,
                                                    "limit_kind": "proposals_per_month", "used": 0, "in_progress": 0,
                                                    "limit": 0, "resets_at": "2027-01-01T00:00:00Z", "plan": "none",
                                                    "plan_name": "No plan"}})

    with pytest.raises(ToolError) as excinfo:
        call(build_server(http_client(handler)), "write_proposal", {"proposal_id": "p1"})
    text = str(excinfo.value)
    assert "402" in text and f"{message} (plan_required)" in text
    assert "{" not in text


def test_instructions_say_what_a_402_means() -> None:
    from proposer_mcp.server import INSTRUCTIONS

    flat = " ".join(INSTRUCTIONS.split())
    assert "402" in flat and "plan_required" in flat and "Settings → Billing" in flat


def test_instructions_state_the_plan_limits_an_agent_will_meet() -> None:
    """D-04, plan 09: the plan's limits and what each refusal means, in words an agent can act on. MCP comes with every
    plan (OD-2), so the limits are the workspace's plan's, not one named plan's."""
    from proposer_mcp.server import INSTRUCTIONS

    flat = " ".join(INSTRUCTIONS.split())
    assert "plan sets how many generations it may start in any rolling 24 hours" in flat
    assert "one generation runs at a time per workspace" in flat
    assert "generation_limit_reached" in flat and "do not retry before resets_at" in flat
    assert "payment_required" in flat and "plan_required" in flat
    assert "409 with the code generation_in_progress" in flat and "wait for it to finish" in flat
    assert "feature_not_in_plan" in flat and "MCP access" in flat


def test_a_feature_refusal_is_shown_as_its_message_and_code() -> None:
    """A key whose plan has no MCP access (403 feature_not_in_plan) reads as the backend's message and code."""
    import httpx
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError

    from .test_review_tools import http_client

    message = "MCP access is not included in the Sales Rep plan. Upgrade the plan in Billing to use it."

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": {"code": "feature_not_in_plan", "message": message,
                                                    "feature": "mcp_access", "plan": "starter",
                                                    "plan_name": "Sales Rep"}})

    with pytest.raises(ToolError) as excinfo:
        call(build_server(http_client(handler)), "write_proposal", {"proposal_id": "p1"})
    text = str(excinfo.value)
    assert "403" in text and f"{message} (feature_not_in_plan)" in text and "{" not in text


def test_another_structured_detail_keeps_everything_it_says() -> None:
    """Only the limit shape (a dict with a code) is reduced to message and code: a 422 for bad exhibits keeps which
    exhibits to fix."""
    import httpx
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError

    from .test_review_tools import http_client

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": {"message": "Invalid exhibits",
                                                    "problems": ["exhibit A: missing title", "exhibit C: no rows"]}})

    with pytest.raises(ToolError) as excinfo:
        call(build_server(http_client(handler)), "update_draft", {"proposal_id": "p1", "draft": {}})
    text = str(excinfo.value)
    assert "422" in text and "Invalid exhibits" in text
    assert "exhibit A: missing title" in text and "exhibit C: no rows" in text
    assert text.index("Invalid exhibits") < text.index("exhibit A")
