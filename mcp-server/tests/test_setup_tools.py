from uuid import uuid4

from proposer_mcp.server import INSTRUCTIONS, build_server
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


def test_all_expands_reviewed_paths_and_explicit_list_is_unchanged():
    client = FakeClient()
    server = build_server(client)
    path = "business.identity.legal_name"
    uid = str(uuid4())
    client.get = lambda url: {"status": "completed", "sections": [{"fields": [
        {"path": path, "status": "empty"}, {"path": "other", "status": "invalid"}]}]}
    for selection in ("all", [path]):
        call(server, "apply_setup_fill", {"fill_id": uid, "accept": selection})
        assert client.calls[-1] == ("POST", f"/setup/autofill/{uid}/apply", None, {"accept": [path], "edits": {}})
        client.calls.clear()
    invalid, _ = call(server, "get_setup_fill", {"fill_id": "../clients"})
    assert "Use the fill id" in invalid[0].text
    assert not client.calls


def test_approved_all_can_confirm_seeded_term():
    client = FakeClient()
    server = build_server(client)
    uid = str(uuid4())
    path = "contracts.details.initial_term_months"
    client.get = lambda url: {"status": "completed", "sections": [{"fields": [
        {"path": path, "status": "same"}, {"path": "unchanged", "status": "same"},
        {"path": "contracts.details.bad", "status": "invalid"}]}]}
    call(server, "apply_setup_fill", {"fill_id": uid, "accept": "all"})
    assert client.calls == [("POST", f"/setup/autofill/{uid}/apply", None, {"accept": [path], "edits": {}})]
