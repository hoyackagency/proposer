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
