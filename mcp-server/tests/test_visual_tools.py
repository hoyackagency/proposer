# mcp-server/tests/test_visual_tools.py
"""Visual tools proxy the visuals API, summarise the state, and never offer a pick."""

import json
import re

from proposer_mcp.server import INSTRUCTIONS, build_server

from .test_planning_tools import FakeClient, call, tool_names

PID = "11111111-1111-4111-8111-111111111111"  # the visuals tools take a proposal UUID, never free path text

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
    call(mcp, "get_visuals", {"proposal_id": PID})
    call(mcp, "generate_visuals", {"proposal_id": PID})
    call(mcp, "regenerate_visual", {"proposal_id": PID, "slot": "cover", "scene": "new scene"})
    call(mcp, "update_visual_slot", {"proposal_id": PID, "slot": "cover", "scene": "new scene"})
    call(mcp, "update_visual_slot", {"proposal_id": PID, "slot": "cover", "skipped": True})
    assert fake.calls == [
        ("GET", f"/proposals/{PID}/visuals", None, None),
        ("POST", f"/proposals/{PID}/visuals/generate", None, None),
        ("POST", f"/proposals/{PID}/visuals/cover/regenerate", None, {"scene": "new scene"}),
        ("PUT", f"/proposals/{PID}/visuals/cover", None, {"scene": "new scene"}),
        ("PUT", f"/proposals/{PID}/visuals/cover", None, {"skipped": True}),
    ]


def test_summary_tells_the_agent_the_owner_must_pick() -> None:
    result = call(build_server(StateClient()), "get_visuals", {"proposal_id": PID})
    content = result[0] if isinstance(result, tuple) else result
    text = "".join(block.text for block in content)
    assert "waiting for the owner's pick" in text and "ready_candidates" in text and "boom" in text


def test_update_proposal_passes_include_visuals_and_instructions_mention_visuals() -> None:
    fake = FakeClient()
    call(build_server(fake), "update_proposal", {"proposal_id": "p1", "include_visuals": False})
    assert fake.calls[-1][3] == {"include_visuals": False}
    assert "generate_visuals" in INSTRUCTIONS and "Proposer UI" in INSTRUCTIONS


class FixedStateClient(FakeClient):
    def __init__(self, state) -> None:
        super().__init__()
        self.state = state

    def request(self, method, path, *, params=None, json=None):
        self.calls.append((method, path, params, json))
        return self.state


def _tool_json(result) -> dict:
    content = result[0] if isinstance(result, tuple) else result
    return json.loads("".join(block.text for block in content))


# A regenerate on a picked slot: the pick stays placed while two new candidates are queued.
PICKED_BUSY = {
    "proposal_id": "p1", "include_visuals": True, "applies": True, "review_in_progress": False,
    "request": {"id": "r2", "status": "queued", "slots": ["cover"], "error": None, "active": True},
    "counts": {"choose": 0, "generating": 0, "failed": 0},
    "slots": [{"slot": "cover", "label": "Cover", "status": "approved", "scene": "s", "caption": None,
               "skipped": False, "approved_candidate_id": "c1",
               "candidates": [{"id": "c3", "status": "queued", "error": None},
                              {"id": "c4", "status": "queued", "error": None},
                              {"id": "c1", "status": "ready", "error": None}]}],
}

# A picked concept that is also skipped, with a newer ready candidate the owner has not chosen yet.
PICKED_SKIPPED_NEWER = {
    "proposal_id": "p1", "include_visuals": True, "applies": True, "review_in_progress": False,
    "request": None,
    "counts": {"choose": 0, "generating": 0, "failed": 0},
    "slots": [{"slot": "concept_1", "label": "Concept 1", "status": "approved", "scene": "s", "caption": "One record",
               "skipped": True, "approved_candidate_id": "c1",
               "candidates": [{"id": "c2", "status": "ready", "error": None},
                              {"id": "c1", "status": "ready", "error": None}]}],
}


def test_picked_slot_with_queued_candidates_reports_work_in_progress() -> None:
    summary = _tool_json(call(build_server(FixedStateClient(PICKED_BUSY)), "get_visuals", {"proposal_id": PID}))
    slot = summary["slots"][0]
    assert slot["status"] == "approved" and slot["has_pick"] is True
    assert slot["generating_candidates"] == 2
    assert "Visuals are generating" in summary["hint"] and "No visual work" not in summary["hint"]


def test_picked_skipped_slot_with_newer_candidate_names_it_and_the_panel() -> None:
    summary = _tool_json(call(build_server(FixedStateClient(PICKED_SKIPPED_NEWER)), "get_visuals", {"proposal_id": PID}))
    slot = summary["slots"][0]
    assert slot["skipped"] is True and slot["newer_ready_candidates"] == 1
    assert "Concept 1" in summary["hint"] and "Visuals panel" in summary["hint"]


def test_regenerate_visual_says_the_candidate_count_varies_and_that_it_can_conflict() -> None:
    import asyncio

    tools = {tool.name: tool for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    description = tools["regenerate_visual"].description
    assert "new candidates for one slot (two by default)" in description and "two new candidates" not in description
    assert "409" in description and "still being generated" in description


def _descriptions() -> dict[str, str]:
    import asyncio

    return {tool.name: tool.description for tool in asyncio.run(build_server(FakeClient()).list_tools())}


def test_generate_visuals_description_says_one_slot() -> None:
    described = _descriptions()
    for name in ("get_visuals", "generate_visuals", "regenerate_visual", "update_visual_slot"):
        assert "cover" in described[name], name
        assert not re.search(r"banner|concept|six|full set|per slot", described[name]), (name, described[name])
    assert "two candidates" in described["generate_visuals"] and "one slot" in described["get_visuals"]
    assert "legacy" in described["get_visuals"]  # retired rows are explained, not hidden
    assert "cover image" in INSTRUCTIONS and "per slot" not in INSTRUCTIONS and "Proposer UI" in INSTRUCTIONS


LEGACY_NEWER = {
    "proposal_id": "p1", "include_visuals": True, "applies": True, "review_in_progress": False, "request": None,
    "counts": {"choose": 0, "generating": 0, "failed": 0},
    "slots": [{"slot": "cover", "label": "Cover", "status": "approved", "scene": "s", "caption": None, "skipped": False,
               "approved_candidate_id": "c1", "legacy": False, "candidates": [{"id": "c1", "status": "ready", "error": None}]},
              {"slot": "concept_1", "label": "Concept 1", "status": "approved", "scene": "s", "caption": "Old caption",
               "skipped": False, "approved_candidate_id": "c8", "legacy": True,
               "candidates": [{"id": "c9", "status": "ready", "error": None}, {"id": "c8", "status": "ready", "error": None}]}],
}


def test_legacy_slots_do_not_drive_the_hint() -> None:
    summary = _tool_json(call(build_server(FixedStateClient(LEGACY_NEWER)), "get_visuals", {"proposal_id": PID}))
    cover, legacy = summary["slots"]
    assert cover["legacy"] is False and legacy["legacy"] is True and legacy["newer_ready_candidates"] == 1
    assert summary["hint"] == "No visual work is in progress."  # a retired row's newer candidate is not a reason to act


CREDITS_MESSAGE = "Comfy Cloud refused the job: subscription or credits required"  # worker.CREDITS_MESSAGE, relayed as request.error
CREDITS_FAILED = {
    "proposal_id": "p1", "include_visuals": True, "applies": True, "review_in_progress": False,
    "request": {"id": "r3", "status": "failed", "slots": ["cover"], "error": CREDITS_MESSAGE, "active": False},
    "counts": {"choose": 0, "generating": 0, "failed": 1},
    "slots": [{"slot": "cover", "label": "Cover", "status": "failed", "scene": "s", "caption": None, "skipped": False,
               "approved_candidate_id": None, "legacy": False,
               "candidates": [{"id": "c5", "status": "failed", "error": CREDITS_MESSAGE}, {"id": "c6", "status": "failed", "error": CREDITS_MESSAGE}]}],
}


def test_hint_shows_credits_message() -> None:
    summary = _tool_json(call(build_server(FixedStateClient(CREDITS_FAILED)), "get_visuals", {"proposal_id": PID}))
    assert summary["hint"] == f"The last generation failed: {CREDITS_MESSAGE}"
    assert summary["slots"][0]["failed_candidates"] == 2 and summary["slots"][0]["last_error"] == CREDITS_MESSAGE
    assert "No visual work" not in summary["hint"]


def test_visual_tools_name_the_credits_hold() -> None:
    """Design §5.9: Generate and Regenerate both answer 409 for ten minutes after Comfy refuses a job for credits; each tool says
    so, quotes the detail, and tells the caller to wait rather than retry."""
    described = {name: " ".join(text.split()) for name, text in _descriptions().items()}
    for name in ("generate_visuals", "regenerate_visual"):
        text = described[name]
        assert "ten minutes after Comfy Cloud refused a job for credits" in text, name
        assert "Comfy Cloud refused the job: subscription or credits required" in text, name
        assert "credits hold" in text and "do not retry in a loop" in text, name
