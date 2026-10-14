# mcp-server/proposer_mcp/tools/visuals.py
"""WS5 visuals: generate, inspect, edit scenes and captions, regenerate and skip.

Picking a candidate happens only in the Proposer UI, where the owner sees the images. There is no pick tool.
"""

from __future__ import annotations

from typing import Any

from ..client import ProposerClient
from ._util import compact


def _summary(state: Any) -> Any:
    if not isinstance(state, dict) or "slots" not in state:
        return state
    counts = state.get("counts") or {}
    request = state.get("request") or {}
    slots = []
    for slot in state.get("slots") or []:
        candidates = slot.get("candidates") or []
        slots.append({
            "slot": slot.get("slot"), "label": slot.get("label"), "status": slot.get("status"),
            "scene": slot.get("scene"), "caption": slot.get("caption"),
            "ready_candidates": sum(1 for c in candidates if c.get("status") == "ready"),
            "failed_candidates": sum(1 for c in candidates if c.get("status") == "failed"),
            "last_error": next((c.get("error") for c in candidates if c.get("error")), None),
        })
    if counts.get("choose"):
        hint = (f"{counts['choose']} slot(s) are waiting for the owner's pick in the Visuals panel of the Proposer UI. "
                "Picking happens only there; tell the owner.")
    elif counts.get("generating") or request.get("active"):
        hint = "Visuals are generating (a full set takes about 10 minutes). Poll get_visuals every 30-60 seconds."
    elif request.get("status") == "failed":
        hint = f"The last generation failed: {request.get('error')}"
    else:
        hint = "No visual work is in progress."
    return {"proposal_id": state.get("proposal_id"), "include_visuals": state.get("include_visuals"),
            "applies": state.get("applies"), "review_in_progress": state.get("review_in_progress"),
            "request": state.get("request"), "counts": counts, "slots": slots, "hint": hint}


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def get_visuals(proposal_id: str) -> dict:
        """Return the proposal's visual slots (WS5): a cover band, three section banners and two captioned concepts.

        Each slot has status approved, skipped, generating, choose (candidates ready and waiting for the owner's
        pick), failed or empty, plus its scene and caption; hint says what to do next. Picking a candidate happens
        only in the Proposer UI, and no tool can do it.
        """
        return _summary(client.get(f"/proposals/{proposal_id}/visuals"))

    @mcp.tool()
    def generate_visuals(proposal_id: str) -> dict:
        """Start visuals for every slot that is not approved, skipped or already generating.

        The art-director Hermes profile writes one scene per slot from the draft, then Comfy Cloud renders two
        candidates per slot (about 10 minutes for a full set). Standard proposals only. Returns 409 while the
        automatic review runs or a generation is already in progress. Poll get_visuals.
        """
        return _summary(client.post(f"/proposals/{proposal_id}/visuals/generate"))

    @mcp.tool()
    def regenerate_visual(proposal_id: str, slot: str, scene: str | None = None) -> dict:
        """Queue two new candidates for one slot, optionally with a new scene.

        slot is one of cover, banner_overview, banner_issues, banner_solutions, concept_1, concept_2. A scene is
        two to four sentences describing only the picture: no names, brands, text, digits, quotes or people.
        """
        return _summary(client.post(f"/proposals/{proposal_id}/visuals/{slot}/regenerate", json=compact(scene=scene)))

    @mcp.tool()
    def update_visual_slot(proposal_id: str, slot: str, scene: str | None = None, caption: str | None = None,
                           skipped: bool | None = None) -> dict:
        """Edit a slot's scene, or a concept slot's caption (at most 100 characters, no $), or skip the slot.

        Editing does not regenerate; call regenerate_visual for new images. A skipped slot gets no image and no
        export warning.
        """
        return _summary(client.put(f"/proposals/{proposal_id}/visuals/{slot}",
                                   json=compact(scene=scene, caption=caption, skipped=skipped)))
