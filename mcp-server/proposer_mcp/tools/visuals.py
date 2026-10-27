# mcp-server/proposer_mcp/tools/visuals.py
"""WS5 visuals: generate, inspect, edit the scene, regenerate and skip the cover.

Picking a candidate happens only in the Proposer UI, where the owner sees the images. There is no pick tool.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from ..client import ProposerClient
from ._util import compact

IN_FLIGHT = ("queued", "submitted")
# The one active slot key, as the backend defines it. A Literal (and a UUID for the proposal) keeps a tool argument from
# carrying path text, such as "cover/pick?", to a route the tool was never meant to reach. A retired key (an older
# proposal's banner or concept) stops here too; the backend answers it with a 409 as the second guard.
SlotKey = Literal["cover"]


def _newer_ready(candidates: list, pick: str | None) -> int:
    """Ready candidates newer than the pick. The list is newest first, so count until the pick is reached."""
    if pick is None:
        return 0
    newer = 0
    for candidate in candidates:
        if candidate.get("id") == pick:
            return newer
        if candidate.get("status") == "ready":
            newer += 1
    return 0


def _hint(counts: dict, request: dict, slots: list[dict]) -> str:
    """One sentence per condition that holds, in order; the no-work sentences only when none holds.

    A retired (legacy) slot is read-only, so nothing in it is a reason to wait or to act."""
    live = [slot for slot in slots if not slot["legacy"]]
    sentences = []
    if request.get("active") or any(slot["generating_candidates"] for slot in live):
        sentences.append("Visuals are generating (the cover takes a few minutes). "
                         "Poll get_visuals every 30-60 seconds.")
    if counts.get("choose"):
        sentences.append(f"{counts['choose']} slot(s) are waiting for the owner's pick in the Visuals panel of the "
                         "Proposer UI. Picking happens only there; tell the owner.")
    newer = [slot["label"] for slot in live if slot["newer_ready_candidates"]]
    if newer:
        sentences.append(f"Newer candidates are ready for {', '.join(newer)}. The owner can switch the pick in the "
                         "Visuals panel of the Proposer UI; until then the current pick stays in the documents.")
    if sentences:
        return " ".join(sentences)
    if request.get("status") == "failed":
        return f"The last generation failed: {request.get('error')}"
    return "No visual work is in progress."


def _summary(state: Any) -> Any:
    if not isinstance(state, dict) or "slots" not in state:
        return state
    counts = state.get("counts") or {}
    request = state.get("request") or {}
    slots = []
    for slot in state.get("slots") or []:
        candidates = slot.get("candidates") or []
        pick = slot.get("approved_candidate_id")
        slots.append({
            "slot": slot.get("slot"), "label": slot.get("label"), "status": slot.get("status"),
            "legacy": bool(slot.get("legacy")), "scene": slot.get("scene"), "caption": slot.get("caption"),
            "has_pick": pick is not None, "skipped": bool(slot.get("skipped")),
            "ready_candidates": sum(1 for c in candidates if c.get("status") == "ready"),
            "generating_candidates": sum(1 for c in candidates if c.get("status") in IN_FLIGHT),
            "newer_ready_candidates": _newer_ready(candidates, pick),
            "failed_candidates": sum(1 for c in candidates if c.get("status") == "failed"),
            "last_error": next((c.get("error") for c in candidates if c.get("error")), None),
        })
    return {"proposal_id": state.get("proposal_id"), "include_visuals": state.get("include_visuals"),
            "applies": state.get("applies"), "review_in_progress": state.get("review_in_progress"),
            "request": state.get("request"), "counts": counts, "slots": slots, "hint": _hint(counts, request, slots)}


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def get_visuals(proposal_id: UUID) -> dict:
        """Return the proposal's visual state (WS5): one slot, the cover picture under the navy band.

        Rows of retired slots that older proposals still hold are listed read-only with legacy true; they are never
        placed. Each slot has status approved, skipped, generating, choose (candidates ready and waiting for the
        owner's pick), failed or empty, plus its scene; hint says what to do next. Picking a candidate happens only
        in the Proposer UI, and no tool can do it.
        """
        return _summary(client.get(f"/proposals/{str(proposal_id)}/visuals"))

    @mcp.tool()
    def generate_visuals(proposal_id: UUID) -> dict:
        """Start the cover when it is not approved, skipped or already generating.

        The art-director Hermes profile writes one scene from the draft, then Comfy Cloud renders two candidates
        (a few minutes). Standard proposals only. Returns 409 while the automatic review runs, while a generation is
        already in progress, or for ten minutes after Comfy Cloud refused a job for credits (the 409 detail then
        reads 'Comfy Cloud refused the job: subscription or credits required'): that is the credits hold, so wait about
        ten minutes and do not retry in a loop. Poll get_visuals.
        """
        return _summary(client.post(f"/proposals/{str(proposal_id)}/visuals/generate"))

    @mcp.tool()
    def regenerate_visual(proposal_id: UUID, slot: SlotKey, scene: str | None = None) -> dict:
        """Queue new candidates for one slot (two by default), optionally with a new scene.

        slot is cover, the only active slot (retired keys are refused). A scene is
        two to four sentences describing only the picture: no names, brands, text, digits, quotes or people.
        An existing pick stays in the documents until the owner picks again in the Visuals panel of the Proposer UI.
        Returns 409 while the slot's earlier candidates are still being generated (each one is a paid job): wait until
        get_visuals shows them settled, then call again. It also returns 409 for ten minutes after Comfy Cloud refused
        a job for credits (the 409 detail reads 'Comfy Cloud refused the job: subscription or credits required'): that is
        the credits hold, so wait about ten minutes and do not retry in a loop.
        """
        return _summary(client.post(f"/proposals/{str(proposal_id)}/visuals/{slot}/regenerate", json=compact(scene=scene)))

    @mcp.tool()
    def update_visual_slot(proposal_id: UUID, slot: SlotKey, scene: str | None = None, caption: str | None = None,
                           skipped: bool | None = None) -> dict:
        """Edit the cover's scene or skip the slot. caption is refused (400): no active slot carries one.

        Editing does not regenerate; call regenerate_visual for new images. A skipped slot gets no image and no
        export warning, but a slot with a pick keeps its image even when skipped: the owner clears the pick in the
        Visuals panel of the Proposer UI first. skipped=false un-skips the slot.
        """
        return _summary(client.put(f"/proposals/{str(proposal_id)}/visuals/{slot}",
                                   json=compact(scene=scene, caption=caption, skipped=skipped)))
