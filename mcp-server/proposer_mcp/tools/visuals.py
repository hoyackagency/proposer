# mcp-server/proposer_mcp/tools/visuals.py
"""WS5 visuals: generate, inspect, edit the scene, regenerate, skip, pick and retry the cover.

For new proposals a vision judge picks the cover from each settled batch by itself; it never queues anything (no retry,
no new batch). The agent reads that verdict here; pick_cover records a pick the owner names, and retry_cover (paid image
generation, within a bounded retry budget) runs only on the owner's ask. Every call from this server acts as the agent,
never as the owner.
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


def _judge_sentence(slot: dict) -> str | None:
    """What the judge did with the cover, in words an agent can relay. None when there is nothing to say."""
    verdict = slot.get("judgement") or {}
    status, reason = verdict.get("status"), verdict.get("reason")
    budget = slot.get("budget") or {}
    label = slot["label"]
    retry = (f" retry_cover exists, but call it only when the owner asks: it starts paid image generation"
             f" ({budget.get('left', 0)} of {budget.get('max', 0)} batches left).")
    kept = " The judge's earlier pick stays in the documents." if verdict.get("kept_earlier_pick") else ""
    if slot.get("picked_by") in ("owner", "agent") and slot.get("has_pick"):
        return f"The {label} pick was made by the {slot['picked_by']}; the judge does not replace it."
    if status in ("pending", "running"):
        return f"The judge is deciding on the {label}; poll get_visuals again shortly."
    if status == "picked" and slot.get("picked_by") == "judge":
        return f"The judge picked the {label} (index {verdict.get('index')}): {reason}."
    if status == "picked" and not slot.get("has_pick"):
        return (f"The judge's {label} pick was cleared, so the {label} has no pick. The owner can pick a candidate or "
                "regenerate under Cover artwork in the Proposer UI, or name one for pick_cover on the owner's ask.")
    if status == "rejected":
        if budget.get("left", 0) <= 0:
            return (f"The judge rejected every {label} candidate: {reason}.{kept} No retries are left, so the {label} "
                    "gets no artwork unless the owner picks a candidate or asks for a fresh round under Cover artwork.")
        return f"The judge rejected every {label} candidate: {reason}.{kept}{retry}"
    if status == "failed":
        return (f"The judge failed on the {label} ({verdict.get('error')}), so nothing was picked for it.{kept} "
                "Name a candidate with pick_cover once the owner chooses one, or leave it to the owner under Cover artwork.")
    return None


def _hint(counts: dict, request: dict, slots: list[dict]) -> str:
    """One sentence per condition that holds, in order; the no-work sentences only when none holds.

    A retired (legacy) slot is read-only, so nothing in it is a reason to wait or to act."""
    live = [slot for slot in slots if not slot["legacy"]]
    sentences = []
    if request.get("active") or any(slot["generating_candidates"] for slot in live):
        sentences.append("Visuals are generating (the cover takes a few minutes). "
                         "Poll get_visuals every 30-60 seconds.")
    for slot in live:
        sentence = _judge_sentence(slot)
        if sentence:
            sentences.append(sentence)
    waiting = [slot for slot in live if slot["status"] == "choose" and not slot.get("judgement")]
    if waiting:
        sentences.append(f"{len(waiting)} slot(s) are waiting for the owner's pick: the judge has not decided yet. "
                         "The owner picks under Cover artwork in the Proposer UI, or tell pick_cover which candidate.")
    newer = [slot["label"] for slot in live if slot["newer_ready_candidates"]]
    if newer:
        sentences.append(f"Newer candidates are ready for {', '.join(newer)}. The owner can switch the pick "
                         "under Cover artwork in the Proposer UI, or name one for pick_cover; until then the current pick "
                         "stays in the documents.")
    if sentences:
        return " ".join(sentences)
    if request.get("status") == "failed":
        return f"The last generation failed: {request.get('error')}"
    return "No visual work is in progress."


def _summary(state: Any, base_url: str = "") -> Any:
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
            "picked_by": slot.get("picked_by"), "judgement": slot.get("judgement"), "budget": slot.get("budget"),
            "candidates": [{
                "id": c.get("id"), "status": c.get("status"), "created_at": c.get("created_at"),
                "batch_id": c.get("batch_id"), "picked": c.get("id") == pick and pick is not None,
                "preview_url": (base_url + c["preview_url"]) if c.get("preview_url") else None,
            } for c in candidates],
        })
    return {"proposal_id": state.get("proposal_id"), "include_visuals": state.get("include_visuals"),
            "applies": state.get("applies"), "review_in_progress": state.get("review_in_progress"),
            "request": state.get("request"), "counts": counts, "slots": slots, "hint": _hint(counts, request, slots)}


def register(mcp: Any, client: ProposerClient) -> None:
    def summary(state: Any) -> Any:
        return _summary(state, client.base_url)

    @mcp.tool()
    def get_visuals(proposal_id: UUID) -> dict:
        """Return the proposal's visual state (WS5): one slot, the cover picture under the navy band.

        Rows of retired slots that older proposals still hold are listed read-only with legacy true; they are never
        placed. Each slot has status approved, skipped, generating, choose (candidates ready and waiting for the
        owner's pick), failed or empty, plus its scene, picked_by, the judge's verdict (judgement) and the retry budget;
        hint says what to do next. For new proposals the cover judge picks automatically; the owner can also pick
        under Cover artwork in the Proposer UI, and pick_cover records a pick the owner names.
        """
        return summary(client.get(f"/proposals/{str(proposal_id)}/visuals"))

    @mcp.tool()
    def generate_visuals(proposal_id: UUID) -> dict:
        """Start the cover when it is not approved, skipped or already generating.

        The art-director Hermes profile writes one scene from the draft, then the picture service makes two candidates
        (a few minutes). Standard proposals only. Returns 409 while the automatic review runs, while a generation is
        already in progress, once the proposal is no longer a Draft (a sent proposal keeps what it shows), or for ten
        minutes after the picture service refused a job for credits (the 409 detail then reads 'We can't make pictures
        right now. Try again later.'): that is the credits hold, so wait about ten minutes and do not retry in a loop. It counts against the cover's retry budget like regenerate_visual: once
        the budget is used it returns 409 'retry budget used; no artwork' until the owner acts in the UI. Poll get_visuals.
        """
        return summary(client.post(f"/proposals/{str(proposal_id)}/visuals/generate", json={"actor": "agent"}))

    @mcp.tool()
    def regenerate_visual(proposal_id: UUID, slot: SlotKey, scene: str | None = None) -> dict:
        """Queue new candidates for one slot (two by default), optionally with a new scene.

        slot is cover, the only active slot (retired keys are refused). A scene is
        two to four sentences describing only the picture: no names, brands, text, digits, quotes or people.
        An existing pick stays in the documents until the owner picks again under Cover artwork in the Proposer UI or names a candidate for pick_cover.
        Returns 409 while the slot's earlier candidates are still being generated (each one is a paid job): wait until
        get_visuals shows them settled, then call again. It also returns 409 once the proposal is
        no longer a Draft, and for ten minutes after the picture service refused a job for credits (the 409 detail reads
        'We can't make pictures right now. Try again later.'): that is the credits hold, so wait about ten minutes and do
        not retry in a loop.
        """
        return summary(client.post(f"/proposals/{str(proposal_id)}/visuals/{slot}/regenerate", json=compact(scene=scene, actor="agent")))

    @mcp.tool()
    def update_visual_slot(proposal_id: UUID, slot: SlotKey, scene: str | None = None, caption: str | None = None,
                           skipped: bool | None = None) -> dict:
        """Edit the cover's scene or skip the slot. caption is refused (400): no active slot carries one.

        Editing does not regenerate; call regenerate_visual for new images. A skipped slot gets no image and no
        export warning, but a slot with a pick keeps its image even when skipped: the owner clears the pick
        under Cover artwork in the Proposer UI (or pick_cover with a null candidate_id) first. skipped=false un-skips the slot.
        Returns 409 once the proposal is no longer a Draft.
        """
        return summary(client.put(f"/proposals/{str(proposal_id)}/visuals/{slot}",
                                   json=compact(scene=scene, caption=caption, skipped=skipped, actor="agent")))

    @mcp.tool()
    def pick_cover(proposal_id: UUID, candidate_id: UUID | None) -> dict:
        """Record the pick for the cover: a ready candidate the owner named, or null to clear the pick.

        For new proposals a vision judge already picks automatically, so use this only when the owner names a
        candidate (get_visuals lists candidates with id and preview_url). It is recorded as an agent pick, which the
        judge never replaces. Returns 404 for a candidate that belongs to another proposal or slot and 409 for one
        that is not ready or when the proposal is no longer a Draft.
        """
        return summary(client.post(f"/proposals/{str(proposal_id)}/visuals/cover/pick",
                                   json={"candidate_id": str(candidate_id) if candidate_id else None, "actor": "agent"}))

    @mcp.tool()
    def retry_cover(proposal_id: UUID, scene: str | None = None) -> dict:
        """Start another round of cover images after the judge rejected a batch. Not part of the automatic flow.

        This starts paid image generation (two pictures): call it only when the owner asks for it. It uses the
        scene the judge revised unless you pass scene (two to four sentences, only the picture: no names, brands,
        text, digits, quotes or people). Returns 409 when the proposal is no longer a Draft, there is no scene, a batch is still generating, a review is
        running, an explicit pick exists or the retry budget (get_visuals budget.left) is used. Poll get_visuals.
        """
        return summary(client.post(f"/proposals/{str(proposal_id)}/visuals/cover/retry", json=compact(scene=scene)))
