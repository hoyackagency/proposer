# mcp-server/tests/test_visual_tools.py
"""Visual tools proxy the visuals API, summarise the state, and pick or retry the cover as the agent."""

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


def test_visual_tools_include_pick_and_retry() -> None:
    names = tool_names(build_server(FakeClient()))
    assert {"get_visuals", "generate_visuals", "regenerate_visual", "update_visual_slot", "pick_cover",
            "retry_cover"} <= names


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
        ("POST", f"/proposals/{PID}/visuals/generate", None, {"actor": "agent"}),
        ("POST", f"/proposals/{PID}/visuals/cover/regenerate", None, {"scene": "new scene", "actor": "agent"}),
        ("PUT", f"/proposals/{PID}/visuals/cover", None, {"scene": "new scene", "actor": "agent"}),
        ("PUT", f"/proposals/{PID}/visuals/cover", None, {"skipped": True, "actor": "agent"}),
    ]


def test_summary_says_choose_slots_wait_for_a_pick() -> None:
    result = call(build_server(StateClient()), "get_visuals", {"proposal_id": PID})
    content = result[0] if isinstance(result, tuple) else result
    text = "".join(block.text for block in content)
    assert "waiting for the owner's pick" in text and "ready_candidates" in text and "boom" in text


def test_update_proposal_passes_include_visuals_and_instructions_mention_visuals() -> None:
    fake = FakeClient()
    call(build_server(fake), "update_proposal", {"proposal_id": "p1", "include_visuals": False})
    assert fake.calls[-1][3] == {"include_visuals": False}
    assert "generate_visuals" in INSTRUCTIONS and "Proposer UI" in INSTRUCTIONS
    assert "no tool picks" not in INSTRUCTIONS and "pick_cover" in INSTRUCTIONS
    assert "retry_cover" in INSTRUCTIONS and "paid image generation" in INSTRUCTIONS and "owner's ask" in INSTRUCTIONS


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


CAND = "22222222-2222-4222-8222-222222222222"


def test_pick_cover_proxies_with_agent_actor() -> None:
    fake = FakeClient()
    call(build_server(fake), "pick_cover", {"proposal_id": PID, "candidate_id": CAND})
    assert fake.calls == [("POST", f"/proposals/{PID}/visuals/cover/pick", None, {"candidate_id": CAND, "actor": "agent"})]


def test_pick_cover_clear_sends_null() -> None:
    fake = FakeClient()
    call(build_server(fake), "pick_cover", {"proposal_id": PID, "candidate_id": None})
    assert fake.calls == [("POST", f"/proposals/{PID}/visuals/cover/pick", None, {"candidate_id": None, "actor": "agent"})]


def test_retry_cover_proxies() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "retry_cover", {"proposal_id": PID})
    call(mcp, "retry_cover", {"proposal_id": PID, "scene": "A calm harbor at dawn."})
    assert fake.calls == [("POST", f"/proposals/{PID}/visuals/cover/retry", None, {}),
                          ("POST", f"/proposals/{PID}/visuals/cover/retry", None, {"scene": "A calm harbor at dawn."})]


def test_retry_cover_description_says_paid_and_not_automatic() -> None:
    text = " ".join(_descriptions()["retry_cover"].split())
    assert "paid image generation" in text and "only when the owner asks" in text and "Not part of the automatic flow" in text


def _judged(status, **extra) -> dict:
    verdict = {"status": status, "decision": status, "index": 1, "candidate_id": "c2", "reason": "clean, no lettering",
               "revised_scene": None, "retry_number": 0, "error": None, "kept_earlier_pick": False, **extra}
    state = json.loads(json.dumps(STATE))
    slot = state["slots"][0]
    slot.update(judgement=verdict, budget={"used": 1, "max": 3, "left": 2}, skipped=False, legacy=False)
    slot["candidates"] = [{"id": "c1", "status": "ready", "error": None, "created_at": "2026-11-01T10:00:00Z",
                           "batch_id": "b1", "preview_url": f"/proposals/{PID}/visuals/candidates/c1/image?size=preview"},
                          {"id": "c2", "status": "ready", "error": None, "created_at": "2026-11-01T10:00:01Z",
                           "batch_id": "b1", "preview_url": None}]
    return state


def test_summary_lists_candidates_with_absolute_preview() -> None:
    state = _judged("picked")
    state["slots"][0].update(status="approved", approved_candidate_id="c1", picked_by="judge")
    slot = _tool_json(call(build_server(FixedStateClient(state)), "get_visuals", {"proposal_id": PID}))["slots"][0]
    first, second = slot["candidates"]
    assert first == {"id": "c1", "status": "ready", "created_at": "2026-11-01T10:00:00Z", "batch_id": "b1",
                     "picked": True, "preview_url": f"http://test/api/v1/proposals/{PID}/visuals/candidates/c1/image?size=preview"}
    assert second["picked"] is False and second["preview_url"] is None
    assert slot["picked_by"] == "judge" and slot["budget"]["left"] == 2 and slot["judgement"]["status"] == "picked"


def test_hint_judge_picked() -> None:
    state = _judged("picked")
    state["slots"][0].update(status="approved", approved_candidate_id="c1", picked_by="judge")
    hint = _tool_json(call(build_server(FixedStateClient(state)), "get_visuals", {"proposal_id": PID}))["hint"]
    assert "judge picked" in hint and "clean, no lettering" in hint
    assert "only there" not in hint and "Picking happens only" not in hint and "No visual work" not in hint


def test_hint_judge_rejected() -> None:
    state = _judged("rejected", reason="stray lettering on both", kept_earlier_pick=True)
    hint = _tool_json(call(build_server(FixedStateClient(state)), "get_visuals", {"proposal_id": PID}))["hint"]
    assert "rejected every Cover candidate: stray lettering on both" in hint
    assert "earlier pick stays" in hint and "retry_cover" in hint and "owner asks" in hint and "paid image generation" in hint
    assert "2 of 3" in hint


def test_hint_judge_failed() -> None:
    state = _judged("failed", error="gateway timeout", reason=None)
    hint = _tool_json(call(build_server(FixedStateClient(state)), "get_visuals", {"proposal_id": PID}))["hint"]
    assert "judge failed" in hint and "gateway timeout" in hint and "pick_cover" in hint


def test_hint_owner_or_agent_pick_is_not_replaced() -> None:
    state = _judged("rejected")
    state["slots"][0].update(status="approved", approved_candidate_id="c1", picked_by="owner")
    hint = _tool_json(call(build_server(FixedStateClient(state)), "get_visuals", {"proposal_id": PID}))["hint"]
    assert "made by the owner" in hint


def test_no_description_says_picking_is_ui_only() -> None:
    for name, text in _descriptions().items():
        flat = " ".join(text.split())
        assert "no tool can" not in flat and "only in the Proposer UI" not in flat, name
    assert "pick_cover" in _descriptions()["get_visuals"]


def test_hint_judge_deciding() -> None:
    for status in ("pending", "running"):
        state = _judged(status, reason=None)
        hint = _tool_json(call(build_server(FixedStateClient(state)), "get_visuals", {"proposal_id": PID}))["hint"]
        assert "judge is deciding" in hint and "poll get_visuals" in hint, status


def test_hint_rejected_with_no_retries_left() -> None:
    state = _judged("rejected", reason="lettering")
    state["slots"][0]["budget"] = {"used": 3, "max": 3, "left": 0}
    hint = _tool_json(call(build_server(FixedStateClient(state)), "get_visuals", {"proposal_id": PID}))["hint"]
    assert "No retries are left" in hint and "no artwork" in hint and "paid image generation" not in hint


def test_hint_after_the_owner_clears_a_judge_pick() -> None:
    state = _judged("picked")
    state["slots"][0].update(status="choose", approved_candidate_id=None, picked_by=None)
    hint = _tool_json(call(build_server(FixedStateClient(state)), "get_visuals", {"proposal_id": PID}))["hint"]
    assert "pick was cleared" in hint and "has no pick" in hint and "pick a candidate or regenerate" in hint
    assert "No visual work is in progress" not in hint


def test_module_docstring_does_not_say_the_judge_queues_retries() -> None:
    from proposer_mcp.tools import visuals

    flat = " ".join(visuals.__doc__.split())
    assert "queue a bounded number of retries" not in flat and "never queues anything" in flat
