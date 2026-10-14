# mcp-server/tests/test_visual_tools.py
"""Visual tools proxy the visuals API, summarise the state, and never offer a pick."""

from proposer_mcp.server import INSTRUCTIONS, build_server

from .test_planning_tools import FakeClient, call, tool_names

STATE = {
    "proposal_id": "p1", "include_visuals": True, "applies": True, "review_in_progress": False,
    "request": {"id": "r1", "status": "done", "slots": ["cover"], "error": None, "active": False},
    "counts": {"choose": 1, "generating": 0, "failed": 0},
    "slots": [{"slot": "cover", "label": "Cover", "status": "choose", "scene": "s", "caption": None,
               "candidates": [{"id": "c1", "status": "ready", "error": None}, {"id": "c2", "status": "failed", "error": "boom"}]}],
}


class StateClient(FakeClient):
    def request(self, method, path, *, params=None, json=None):
        self.calls.append((method, path, params, json))
        return STATE


def test_visual_tools_are_registered_without_a_pick() -> None:
    names = tool_names(build_server(FakeClient()))
    assert {"get_visuals", "generate_visuals", "regenerate_visual", "update_visual_slot"} <= names
    assert not {name for name in names if "pick" in name or "approve" in name}


def test_tools_proxy_the_visuals_endpoints() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "get_visuals", {"proposal_id": "p1"})
    call(mcp, "generate_visuals", {"proposal_id": "p1"})
    call(mcp, "regenerate_visual", {"proposal_id": "p1", "slot": "cover", "scene": "new scene"})
    call(mcp, "update_visual_slot", {"proposal_id": "p1", "slot": "concept_1", "caption": "One record"})
    call(mcp, "update_visual_slot", {"proposal_id": "p1", "slot": "banner_issues", "skipped": True})
    assert fake.calls == [
        ("GET", "/proposals/p1/visuals", None, None),
        ("POST", "/proposals/p1/visuals/generate", None, None),
        ("POST", "/proposals/p1/visuals/cover/regenerate", None, {"scene": "new scene"}),
        ("PUT", "/proposals/p1/visuals/concept_1", None, {"caption": "One record"}),
        ("PUT", "/proposals/p1/visuals/banner_issues", None, {"skipped": True}),
    ]


def test_summary_tells_the_agent_the_owner_must_pick() -> None:
    result = call(build_server(StateClient()), "get_visuals", {"proposal_id": "p1"})
    content = result[0] if isinstance(result, tuple) else result
    text = "".join(block.text for block in content)
    assert "waiting for the owner's pick" in text and "ready_candidates" in text and "boom" in text


def test_update_proposal_passes_include_visuals_and_instructions_mention_visuals() -> None:
    fake = FakeClient()
    call(build_server(fake), "update_proposal", {"proposal_id": "p1", "include_visuals": False})
    assert fake.calls[-1][3] == {"include_visuals": False}
    assert "generate_visuals" in INSTRUCTIONS and "Proposer UI" in INSTRUCTIONS
