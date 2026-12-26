import asyncio
from uuid import uuid4

from proposer_mcp.server import INSTRUCTIONS, build_server
from proposer_mcp.tools.setup import ONBOARD
from tests.test_http_app import MCP_HEADERS, auth, make_client, rpc
from tests.test_planning_tools import FakeClient, call, tool_names


def test_interview_tool_calls():
    client = FakeClient()
    server = build_server(client)
    assert {"get_setup_status", "next_setup_question", "answer_setup_question", "get_setup_fill",
            "apply_setup_fill", "get_setup_prompt"} <= tool_names(server)
    assert "get_setup_status" in INSTRUCTIONS and "apply_setup_fill" in INSTRUCTIONS
    call(server, "get_setup_status", {})
    call(server, "next_setup_question", {})
    call(server, "answer_setup_question", {"section": "services", "answer": "Repairs"})
    call(server, "get_setup_prompt", {"scope": "step:account"})
    assert client.calls == [("GET", "/setup/status", None, None), ("GET", "/setup/interview/next", None, None),
                            ("POST", "/setup/interview/answer", None, {"section": "services", "text": "Repairs"}),
                            ("GET", "/setup/prompts", {"scope": "step:account"}, None)]


def test_the_example_is_said_to_be_made_up():
    tools = {tool.name: tool for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    assert "The example is made up. Say so when you show it" in tools["next_setup_question"].description


def test_all_expands_reviewed_paths_and_explicit_list_is_unchanged():
    client = FakeClient()
    server = build_server(client)
    path = "business.identity.legal_name"
    uid = str(uuid4())
    client.get = lambda url: {"status": "completed", "sections": [{"fields": [
        {"path": path, "status": "empty"}, {"path": "other", "status": "invalid"}]}]}
    for selection in ("all", [path]):
        call(server, "apply_setup_fill", {"fill_id": uid, "accept": selection})
        assert client.calls[-1] == ("POST", f"/setup/autofill/{uid}/apply", None, {"accept": [path], "edits": {}, "own": True})
        client.calls.clear()
    invalid, _ = call(server, "get_setup_fill", {"fill_id": "../clients"})
    assert "Use the fill id" in invalid[0].text
    assert not client.calls


def test_all_never_takes_a_price_or_the_kind_of_work_along():
    client = FakeClient()
    server = build_server(client)
    uid, name, rate = str(uuid4()), "business.identity.legal_name", "services.commercial.default_billing_rate"
    fields = [{"path": name, "status": "empty"}, {"path": rate, "label": "Default billing rate", "status": "empty", "proposed": 0,
                                                  "own_yes": True}]
    client.get = lambda url: {"status": "completed", "sections": [{"fields": fields}]}
    answer, _ = call(server, "apply_setup_fill", {"fill_id": uid, "accept": "all", "edits": {rate: 90}})
    assert client.calls == [("POST", f"/setup/autofill/{uid}/apply", None, {"accept": [name], "edits": {}, "own": True})]
    assert "left_out" in answer[0].text and rate in answer[0].text
    client.calls.clear()
    del fields[0]
    answer, _ = call(server, "apply_setup_fill", {"fill_id": uid, "accept": "all"})
    assert "Ask the owner about each of these" in answer[0].text and not client.calls
    call(server, "apply_setup_fill", {"fill_id": uid, "accept": [rate]})
    assert client.calls[-1][-1] == {"accept": [rate], "edits": {}, "own": True}


def test_a_question_that_was_passed_over_is_named():
    client = FakeClient()
    call(build_server(client), "next_setup_question", {"passed_over": ["services", "contracts"]})
    assert client.calls == [("GET", "/setup/interview/next", {"passed_over": ["services", "contracts"]}, None)]


def test_approved_all_can_confirm_seeded_term():
    client = FakeClient()
    server = build_server(client)
    uid = str(uuid4())
    path = "contracts.details.initial_term_months"
    client.get = lambda url: {"status": "completed", "sections": [{"fields": [
        {"path": path, "status": "same"}, {"path": "unchanged", "status": "same"},
        {"path": "contracts.details.bad", "status": "invalid"}]}]}
    call(server, "apply_setup_fill", {"fill_id": uid, "accept": "all"})
    assert client.calls == [("POST", f"/setup/autofill/{uid}/apply", None, {"accept": [path], "edits": {}, "own": True})]


def test_onboard_prompt_is_listed_and_returns_one_user_message():
    client = FakeClient()
    server = build_server(client)
    listed = {prompt.name: prompt for prompt in asyncio.run(server.list_prompts())}
    assert listed["onboard"].title == "Set up my workspace"
    assert not listed["onboard"].arguments
    messages = asyncio.run(server.get_prompt("onboard", {})).messages
    assert [(message.role, message.content.text) for message in messages] == [("user", ONBOARD)]
    assert not client.calls  # reading the prompt changes and asks nothing


def test_every_tool_the_onboard_prompt_and_first_instructions_name_exists():
    names = tool_names(build_server(FakeClient()))
    # Some clients read only the start of the instructions.
    first = INSTRUCTIONS[:512]
    assert "onboard me" in first and "only after the owner says yes" in first and "Keep services separate." in first
    for text in (ONBOARD, first):
        for tool in ("get_setup_status", "next_setup_question", "answer_setup_question", "apply_setup_fill"):
            assert tool in text and tool in names


def test_onboard_prompt_over_http_needs_sign_in():
    with make_client() as http:
        refused = http.post("/mcp", json=rpc("prompts/get", {"name": "onboard"}), headers=MCP_HEADERS)
        assert refused.status_code == 401 and "NorthStar workspace" not in refused.text
        headers = {**auth(), "MCP-Protocol-Version": "2025-06-18"}
        assert '"onboard"' in http.post("/mcp", json=rpc("prompts/list"), headers=headers).text
        answer = http.post("/mcp", json=rpc("prompts/get", {"name": "onboard"}), headers=headers)
    assert answer.status_code == 200 and "Help me finish setting up my NorthStar workspace" in answer.text
