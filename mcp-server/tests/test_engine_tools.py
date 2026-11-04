# mcp-server/tests/test_engine_tools.py
from proposer_mcp.server import INSTRUCTIONS, build_server

from .test_planning_tools import FakeClient, call, tool_names


def test_engine_tools_registered_and_documented() -> None:
    names = tool_names(build_server(FakeClient()))
    assert {"run_engines", "list_engine_runs", "get_engine_run", "adopt_engine_run", "get_engine_client_view", "set_engine_offer"} <= names
    assert "run_engines" in INSTRUCTIONS


def test_engine_tools_proxy_the_api() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "run_engines", {"proposal_id": "p1", "inputs": {"a": 1}})
    call(mcp, "list_engine_runs", {"proposal_id": "p1"})
    call(mcp, "get_engine_run", {"proposal_id": "p1", "run_id": "r1"})
    call(mcp, "adopt_engine_run", {"proposal_id": "p1", "run_id": "r1"})
    call(mcp, "get_engine_client_view", {"proposal_id": "p1", "run_id": "r1"})
    call(mcp, "set_engine_offer", {"proposal_id": "p1", "run_id": "r1", "row_id": "R2@30"})
    assert fake.calls == [
        ("POST", "/proposals/p1/engine-runs", None, {"a": 1}),
        ("GET", "/proposals/p1/engine-runs", None, None),
        ("GET", "/proposals/p1/engine-runs/r1", None, None),
        ("POST", "/proposals/p1/engine-runs/r1/adopt", None, None),
        ("GET", "/proposals/p1/engine-runs/r1/client-view", None, None),
        ("PUT", "/proposals/p1/engine-offer", None, {"run_id": "r1", "row_id": "R2@30"}),
    ]


def test_update_draft_passes_milestone_scope() -> None:
    fake = FakeClient()
    call(build_server(fake), "update_draft", {"proposal_id": "p1", "milestone_scope": {"M1": "Builds."}})
    assert fake.calls[-1] == ("PATCH", "/proposals/p1/agents/draft", None, {"milestone_scope": {"M1": "Builds."}})


def test_update_gov_draft_passes_milestone_scope() -> None:
    fake = FakeClient()
    call(build_server(fake), "update_gov_draft", {"proposal_id": "p1", "milestone_scope": {"M1": "Builds."}})
    assert fake.calls[-1] == ("PATCH", "/proposals/p1/agents/draft", None, {"template_key": "gov", "milestone_scope": {"M1": "Builds."}})


def test_offer_status_tool() -> None:
    fake = FakeClient()
    call(build_server(fake), "get_engine_offer_status", {"proposal_id": "p1"})
    assert fake.calls == [("GET", "/proposals/p1/engine-offer", None, None)]


def test_clear_offer_tool() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    assert "clear_engine_offer" in tool_names(mcp)
    call(mcp, "clear_engine_offer", {"proposal_id": "p1"})
    assert fake.calls == [("DELETE", "/proposals/p1/engine-offer", None, None)]


def test_run_engines_documents_the_milestone_plan() -> None:
    import asyncio

    descriptions = {tool.name: tool.description for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    text = descriptions["run_engines"]
    assert "milestone_plan" in text and '"rest"' in text and "exactly once" in text and "never put money" in text


def _descriptions() -> dict[str, str]:
    import asyncio

    return {tool.name: " ".join(tool.description.split()) for tool in asyncio.run(build_server(FakeClient()).list_tools())}


def test_run_engines_says_the_note_reaches_the_client_and_states_the_limits() -> None:
    text = _descriptions()["run_engines"]
    assert "printed after the milestone's scope in the price table" in text and "condition for the client" in text
    assert "label (up to 80 characters)" in text and "note (up to 300)" in text and "at most one rule entry" in text


def test_run_engines_keeps_the_next_steps_with_the_status_sentence() -> None:
    text = _descriptions()["run_engines"]
    assert "runs are immutable). Then adopt_engine_run and set_engine_offer; documents read only the client view." in text
    assert "hours in them. Then adopt_engine_run" not in text


def test_offer_status_documents_the_plan_label_and_note() -> None:
    text = _descriptions()["get_engine_offer_status"]
    assert "milestones (id, titles" in text and "label and note" in text and "milestone plan" in text


def test_mcp_set_offer_passes_exception_reason() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "set_engine_offer", {"proposal_id": "p1", "run_id": "r1", "row_id": "R5@30", "exception_reason": "approved"})
    assert fake.calls[-1] == ("PUT", "/proposals/p1/engine-offer", None,
                              {"run_id": "r1", "row_id": "R5@30", "exception_reason": "approved"})
    call(mcp, "set_engine_offer", {"proposal_id": "p1", "run_id": "r1", "row_id": "R2@30"})
    assert fake.calls[-1][3] == {"run_id": "r1", "row_id": "R2@30"}
