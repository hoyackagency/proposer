"""Visual slots for a proposal: derived status, the state payload and the owner's actions.

Only the active slots (the cover) take new work. The retired keys older proposals still hold are listed read-only
with `legacy: true`; an action on one is refused with a 409, except clearing a pick."""

from __future__ import annotations

import json
import logging
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import func
from sqlmodel import select

from app.core import plan_features
from app.core.config import COMFYUI_LOCAL_MODEL, get_settings
from app.models import Client, Proposal
from app.models.visual import (CoverJudgeState, ProposalVisualCandidate, ProposalVisualJudgement, ProposalVisualRequest,
                               ProposalVisualSlot)
from app.services.offers import SENT_LOCK, is_draft
from app.services.visuals import guard, prompts, slots, storage
from app.services.visuals.comfy import uses_gemini
from app.services.visuals.config import VisualConfig, load_config

LOG = logging.getLogger(__name__)
ACTIVE = ("queued", "writing")
IN_FLIGHT = ("queued", "submitting", "submitted")
UNSET = object()


class VisualConflict(ValueError):
    """The action conflicts with work in progress (HTTP 409)."""


class VisualRejected(ValueError):
    """The request or the text is not acceptable (HTTP 400)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


# Comfy credits (design §5.9). A Comfy 402 fails the queued candidates and the request with CREDITS_MESSAGE (worker.py), and
# for CREDITS_HOLD after the refusal Generate and Regenerate answer 409 with the same message, so a known-empty account does
# not spend an art-director call per click. The message lives here because worker.py imports this module, not the reverse.
# The marker is process memory (the worker runs in the API process); a restart clears it.
UNAVAILABLE = "We can't make pictures right now. Try again later."  # names no supplier; the cause goes to the log
CREDITS_MESSAGE = UNAVAILABLE
NO_DRAFT = "There is no standard draft to illustrate"
CHECK_FAILED = "We couldn't pick a cover. Choose one yourself."
CREDITS_HOLD = timedelta(minutes=10)
credits_exhausted_since: datetime | None = None


def mark_credits_exhausted() -> None:
    """Record a Comfy credits refusal now; the worker calls it after a 402."""
    global credits_exhausted_since
    credits_exhausted_since = _now()
    LOG.warning("the picture service refused a job: subscription or credits required; no new pictures for %s", CREDITS_HOLD)


def clear_credits_marker() -> None:
    """Forget the refusal (the tests start every test clear; a restart does the same)."""
    global credits_exhausted_since
    credits_exhausted_since = None


def credits_exhausted() -> bool:
    """Whether Comfy refused a job for credits less than CREDITS_HOLD ago."""
    since = credits_exhausted_since  # read once: the worker may set or clear it meanwhile
    return since is not None and _now() - since < CREDITS_HOLD


def shown_error(stored: str | None) -> str | None:
    """A stored picture error as a person reads it. The rows keep the cause (a supplier's answer, a config error, a time
    out), which the worker also logs; only a sentence that is already plain is passed on."""
    return stored if not stored or stored in (SENT_LOCK, NO_DRAFT) else UNAVAILABLE


def standard_draft(session, proposal):
    """The latest draft when it is a standard Hoyack draft, else None."""
    from app.services import engine_pricing
    from app.services.proposal_writer_service import latest_proposal_draft

    try:
        draft = latest_proposal_draft(session, proposal.id)
    except ValueError:
        return None
    if draft is None or not engine_pricing.standard_template(session, proposal, draft):
        return None
    return draft


def applies(session, proposal, draft) -> bool:
    """Visuals are placed only on standard drafts with the switch on."""
    from app.services import engine_pricing

    return (bool(getattr(proposal, "include_visuals", True)) and draft is not None
            and engine_pricing.standard_template(session, proposal, draft))


def slot_rows(session, proposal_id) -> dict[str, ProposalVisualSlot]:
    rows = session.exec(select(ProposalVisualSlot).where(ProposalVisualSlot.proposal_id == proposal_id)).all()
    return {row.slot: row for row in rows}


def candidates_by_slot(session, proposal_id) -> dict[str, list[ProposalVisualCandidate]]:
    """Every slot's candidates, newest first."""
    rows = session.exec(select(ProposalVisualCandidate).where(ProposalVisualCandidate.proposal_id == proposal_id)
                        .order_by(ProposalVisualCandidate.created_at.desc())).all()
    grouped: dict[str, list[ProposalVisualCandidate]] = {key: [] for key in slots.SLOT_KEYS}
    for row in rows:
        grouped.setdefault(row.slot, []).append(row)
    return grouped


def active_request(session, proposal_id) -> ProposalVisualRequest | None:
    return session.exec(select(ProposalVisualRequest).where(ProposalVisualRequest.proposal_id == proposal_id,
                                                            ProposalVisualRequest.status.in_(ACTIVE))).first()


def latest_request(session, proposal_id) -> ProposalVisualRequest | None:
    return session.exec(select(ProposalVisualRequest).where(ProposalVisualRequest.proposal_id == proposal_id)
                        .order_by(ProposalVisualRequest.created_at.desc())).first()


def slot_status(key: str, row, slot_candidates: list, requested: set[str]) -> str:
    """approved > skipped > generating > choose > failed > empty (spec: the first rule that matches wins)."""
    if row is not None and row.approved_candidate_id is not None:
        if any(c.id == row.approved_candidate_id and c.status == "ready" for c in slot_candidates):
            return "approved"
    if row is not None and row.skipped:
        return "skipped"
    if key in requested or any(c.status in IN_FLIGHT for c in slot_candidates):
        return "generating"
    if any(c.status == "ready" for c in slot_candidates):
        return "choose"
    return "failed" if slot_candidates else "empty"


def statuses(session, proposal_id) -> dict[str, str]:
    """The derived status of each active slot; retired slots are not generated, so they never take part."""
    rows, grouped = slot_rows(session, proposal_id), candidates_by_slot(session, proposal_id)
    request = active_request(session, proposal_id)
    requested = set(request.slots) if request else set()
    return {key: slot_status(key, rows.get(key), grouped[key], requested) for key in slots.ACTIVE_KEYS}


def _image_url(proposal_id, candidate_id, size: str) -> str:
    return f"/proposals/{proposal_id}/visuals/candidates/{candidate_id}/image?size={size}"


def _candidate_payload(candidate: ProposalVisualCandidate, approved_id) -> dict:
    ready = candidate.status == "ready"
    return {
        "id": str(candidate.id),
        "status": candidate.status,
        "error": shown_error(candidate.error),
        "created_at": candidate.created_at.isoformat() if candidate.created_at else None,
        "approved": candidate.id == approved_id,
        "batch_id": str(candidate.batch_id) if candidate.batch_id else None,
        "preview_url": _image_url(candidate.proposal_id, candidate.id, "preview") if ready else None,
        "print_url": _image_url(candidate.proposal_id, candidate.id, "print") if ready else None,
    }


def _request_payload(request: ProposalVisualRequest | None) -> dict | None:
    if request is None:
        return None
    return {
        "id": str(request.id), "status": request.status, "slots": request.slots, "error": shown_error(request.error),
        "active": request.status in ACTIVE,
        "created_at": request.created_at.isoformat() if request.created_at else None,
        "finished_at": request.finished_at.isoformat() if request.finished_at else None,
    }


def _judgement_payload(session, proposal_id, key: str, row: ProposalVisualSlot | None, grouped: list) -> dict | None:
    """The latest verdict for the slot, or None. kept_earlier_pick is derived, not stored: the judge turned the newest
    batch down (rejected, failed or skipped) while its own earlier pick, from another batch, stays placed."""
    judgement = latest_judgement(session, proposal_id, key)
    if judgement is None:
        return None
    picked = next((c for c in grouped if row is not None and c.id == row.approved_candidate_id), None)
    kept = (judgement.status in ("rejected", "failed", "skipped") and row is not None and row.picked_by == "judge"
            and picked is not None and picked.batch_id != judgement.batch_id)
    return {
        "status": judgement.status,
        "decision": judgement.status,
        "index": judgement.index,
        "candidate_id": str(judgement.candidate_id) if judgement.candidate_id else None,
        "reason": judgement.reason,
        "revised_scene": judgement.revised_scene,
        "retry_number": judgement.retry_number,
        "error": CHECK_FAILED if judgement.error else None,
        "batch_id": str(judgement.batch_id),
        "kept_earlier_pick": bool(kept),
    }


def state(session, proposal) -> dict:
    from app.services.adversarial import service as adversarial
    from app.services.visuals import placement  # it reads this module

    draft = standard_draft(session, proposal)
    rows, grouped = slot_rows(session, proposal.id), candidates_by_slot(session, proposal.id)
    request = active_request(session, proposal.id)
    requested = set(request.slots) if request else set()
    counts = {"choose": 0, "generating": 0, "failed": 0}
    payload = []
    for slot in slots.SLOTS:
        row = rows.get(slot.key)
        legacy = slot.key not in slots.ACTIVE_KEYS
        if legacy and row is None and not grouped[slot.key]:
            continue  # a retired slot is listed only for a proposal that still holds something in it
        status = slot_status(slot.key, row, grouped[slot.key], requested)
        if status in counts and not legacy:
            counts[status] += 1
        approved_id = row.approved_candidate_id if row else None
        payload.append({
            "slot": slot.key, "label": slot.label, "kind": slot.kind, "status": status, "legacy": legacy,
            "scene": row.scene if row else None, "caption": row.caption if row else None,
            "approved_candidate_id": str(approved_id) if approved_id else None,
            "skipped": bool(row.skipped) if row else False,
            "look": cover_look(proposal) if slot.key == JUDGE_SLOT else None,
            "picked_by": (row.picked_by if row else None) if approved_id else None,
            "judgement": None if legacy else _judgement_payload(session, proposal.id, slot.key, row, grouped[slot.key]),
            "budget": None if legacy else budget(session, proposal.id, slot.key),
            "candidates": [_candidate_payload(c, approved_id) for c in grouped[slot.key]],
        })
    return {
        "proposal_id": str(proposal.id),
        "include_visuals": bool(proposal.include_visuals),
        "locked": None if is_draft(proposal) else SENT_LOCK,  # why nothing here can change; reading stays open
        "standard": draft is not None,
        "applies": draft is not None and bool(proposal.include_visuals),
        "review_in_progress": bool(adversarial.answers_running(session, proposal.id)),  # what holds a person here: a pass alone
        "request": _request_payload(latest_request(session, proposal.id)),
        "slots": payload,
        "counts": counts,
        "file_has_old_cover": placement.file_has_old_cover(session, proposal),  # so the page says to export it again
    }


def _config(session) -> VisualConfig:
    try:
        return load_config(session)
    except (ValueError, RuntimeError) as exc:  # RuntimeError: the art profile is not attested
        LOG.warning("visuals config refused: %s", exc)
        raise VisualRejected(UNAVAILABLE) from exc


def _require_standard(session, proposal):
    draft = standard_draft(session, proposal)
    if draft is None:
        raise VisualRejected("Cover artwork needs a standard proposal with a draft. Write the draft first.")
    return draft


def _require_draft(proposal) -> None:
    """What a proposal shows stays as it was sent; every action below refuses first."""
    if not is_draft(proposal):
        raise VisualConflict(SENT_LOCK)


def _require_no_review(session, proposal) -> None:
    from app.services.adversarial import service as adversarial

    # A person makes and picks a cover while the automatic review runs (17-54); only a draft being written holds it.
    if adversarial.answers_running(session, proposal.id):
        raise VisualConflict("Your answers are being put into the proposal. Make the cover when that is done, in a few minutes.")


def _require_covers(proposal) -> None:
    """The plan includes graphical covers (Founder Edition), else FeatureNotInPlan (HTTP 403, or 402 when a failed
    payment is why). Paid image generation starts only at start_generation, regenerate and retry_cover, which call this
    first, before anything is written or queued; queue_candidates itself also runs for work already admitted (the art
    director's scenes, the judge's retry), which finishes when the plan changes."""
    plan_features.require(proposal.organization_id, plan_features.COVERS)


def _require_active(key: str) -> slots.Slot:
    """The slot for a key that takes new work. An unknown key stays a LookupError (404); a retired one is a 409."""
    slot = slots.get(key)
    if key not in slots.ACTIVE_KEYS:
        raise VisualConflict(f"slot retired: {key} is shown for reference only and is no longer generated or placed")
    return slot


def _covered(session, proposal_id, key: str) -> bool:
    request = active_request(session, proposal_id)
    return request is not None and key in request.slots


def _in_flight(session, proposal_id, key: str) -> bool:
    """Whether the slot has candidates queued or submitted (paid jobs that have not settled)."""
    return session.exec(select(ProposalVisualCandidate.id).where(
        ProposalVisualCandidate.proposal_id == proposal_id, ProposalVisualCandidate.slot == key,
        ProposalVisualCandidate.status.in_(IN_FLIGHT)).limit(1)).first() is not None


def slot_row(session, proposal_id, key: str) -> ProposalVisualSlot:
    """The slot's row, created when missing. The caller commits."""
    row = session.exec(select(ProposalVisualSlot).where(ProposalVisualSlot.proposal_id == proposal_id,
                                                        ProposalVisualSlot.slot == key)).first()
    if row is None:
        row = ProposalVisualSlot(proposal_id=proposal_id, slot=key)
        session.add(row)
    return row


def image_model(cfg: VisualConfig) -> str:
    """Choose the same configured renderer for cover candidates and settings samples."""
    settings = get_settings()
    configured = cfg.image_model.strip() if settings.comfyui_cloud else ""
    return settings.comfyui_model.strip() or configured or COMFYUI_LOCAL_MODEL


def cover_look(proposal) -> str | None:
    """The look a person wrote for this proposal alone; None: the workspace's look."""
    from app.services.charts import choices  # deferred: the charts read this package

    shows = choices.of(proposal)
    return (shows.cover.look or None) if shows is not None and shows.cover is not None else None


def _save_look(session, proposal, look: str | None) -> None:
    """Kept with what the proposal shows, with the row locked so that a redraft that runs keeps it. The caller commits."""
    from app.services import defaults_snapshot, settings_store

    locked = defaults_snapshot._locked(session, proposal.id)
    if locked is None:
        raise LookupError("Proposal not found")
    _require_draft(locked)  # it may have been sent since the caller read it
    snapshot = locked.defaults_snapshot or defaults_snapshot.current_defaults(
        session, settings_store.organization_for(session, locked)).model_dump(mode="json")
    shows = snapshot.get("shows") or {"v": 1, "drawings": "old", "graphs": None}
    locked.defaults_snapshot = {**snapshot, "shows": {**shows, "cover": {"look": look} if look else None}}
    session.add(locked)


def queue_candidates(session, proposal_id, key: str, scene: str, cfg: VisualConfig) -> list[ProposalVisualCandidate]:
    """Queue cfg.candidates_per_slot candidates for one slot as one batch (one shared batch_id). The caller commits."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is not None and proposal.membership_id is not None:
        raise VisualConflict("Cover generation is unavailable for private drafts")
    slot = slots.get(key)
    model = image_model(cfg)
    gemini = uses_gemini(model)
    if proposal is None:
        prompt = prompts.build(key, scene, cfg.style, qwen=not gemini)
    else:
        from app.services.settings_store import get_org_settings
        visuals = get_org_settings(session, proposal).visuals
        prompt = prompts.build(key, scene, cover_look(proposal) or visuals.style_prompt, qwen=not gemini, scene_direction=visuals.scene_direction)
    batch_id = uuid4()
    queued = []
    for _ in range(cfg.candidates_per_slot):
        candidate = ProposalVisualCandidate(proposal_id=proposal_id, slot=key, scene=scene, prompt=prompt, batch_id=batch_id,
                                            model=model, resolution=cfg.resolution if gemini else "2K",
                                            aspect_ratio=slot.aspect_ratio, seed=random.randint(0, 2**31 - 1))
        session.add(candidate)
        queued.append(candidate)
    return queued


def start_generation(session, proposal, actor: str = "agent") -> ProposalVisualRequest:
    """Queue the art director for every open slot. An agent's Generate on a judge-eligible proposal is refused (409) once
    the cover's retry budget is used, like an agent regenerate or retry; the owner's is never refused for budget and,
    once every check passed, starts a new budget (owner_reset_at)."""
    from app.services.proposal_writer_service import _latest_writer_run, lock_proposal_drafts

    if proposal.membership_id is not None:
        raise VisualConflict("Cover generation is unavailable for private drafts")
    _require_draft(proposal)
    _require_covers(proposal)
    _require_standard(session, proposal)
    _require_no_review(session, proposal)
    lock_proposal_drafts(session, proposal.id)  # simultaneous Generates queue here; the second then sees the first's request
    if active_request(session, proposal.id) is not None:
        raise VisualConflict("A cover is already being generated for this proposal")
    if credits_exhausted():  # before any config, attestation or scene write: a refused account costs no art-director call
        raise VisualConflict(CREDITS_MESSAGE)
    _config(session)
    wanted = [key for key, status in statuses(session, proposal.id).items() if status not in ("approved", "skipped", "generating")]
    if not wanted:
        raise VisualRejected("This proposal already has a cover, has none by choice, or is getting one now")
    if actor != "owner" and JUDGE_SLOT in wanted and judge_eligible(session, proposal):
        _require_budget(session, proposal.id, JUDGE_SLOT)
    run = _latest_writer_run(session, proposal.id)
    request = ProposalVisualRequest(proposal_id=proposal.id, slots_json=json.dumps(wanted), draft_run_id=run.id if run else None)
    session.add(request)
    if actor == "owner" and JUDGE_SLOT in wanted:  # only after every check passed: a refused Generate leaves the row alone
        row = slot_row(session, proposal.id, JUDGE_SLOT)
        row.updated_at = row.owner_reset_at = _now()
    session.commit()
    session.refresh(request)
    return request


BUDGET_EXHAUSTED = "retry budget used; no artwork"


def budget(session, proposal_id, key: str) -> dict:
    """The slot's batch budget: the batches (distinct batch_id) the slot holds that were created after the owner's last
    own action (all of them when there was none), except a batch whose judgement is skipped, against
    1 + cover_judge_max_retries. A batch counts from the moment it is queued, so every Generate, regenerate and retry
    uses budget whether or not the judge has seen it yet. {"used", "max", "left"}."""
    row = session.exec(select(ProposalVisualSlot).where(ProposalVisualSlot.proposal_id == proposal_id,
                                                        ProposalVisualSlot.slot == key)).first()
    reset = _aware(row.owner_reset_at) if row is not None and row.owner_reset_at is not None else None
    starts = session.exec(select(ProposalVisualCandidate.batch_id, func.min(ProposalVisualCandidate.created_at)).where(
        ProposalVisualCandidate.proposal_id == proposal_id, ProposalVisualCandidate.slot == key,
        ProposalVisualCandidate.batch_id.is_not(None)).group_by(ProposalVisualCandidate.batch_id)).all()
    skipped = set(session.exec(select(ProposalVisualJudgement.batch_id).where(
        ProposalVisualJudgement.proposal_id == proposal_id, ProposalVisualJudgement.slot == key,
        ProposalVisualJudgement.status == "skipped")).all())
    used = sum(1 for batch_id, created in starts
               if batch_id not in skipped and (reset is None or _aware(created) >= reset))
    try:
        retries = load_config(session).cover_judge_max_retries
    except (ValueError, RuntimeError) as exc:
        LOG.warning("cover retry budget: the visuals config could not be loaded (%s); using the default %d retries", exc,
                    VisualConfig().cover_judge_max_retries)
        retries = VisualConfig().cover_judge_max_retries
    maximum = 1 + retries
    return {"used": used, "max": maximum, "left": max(maximum - used, 0)}


def _require_budget(session, proposal_id, key: str) -> None:
    if budget(session, proposal_id, key)["left"] <= 0:
        raise VisualConflict(BUDGET_EXHAUSTED)


def regenerate(session, proposal, key: str, scene: str | None = None, actor: str = "agent") -> list[ProposalVisualCandidate]:
    """New candidates for a slot. The owner's regenerate starts a new retry budget; an agent's counts against it and is
    refused (409) once 1 + cover_judge_max_retries batches are used."""
    _require_active(key)
    _require_draft(proposal)
    _require_covers(proposal)
    _require_standard(session, proposal)
    _require_no_review(session, proposal)
    if _covered(session, proposal.id, key):
        raise VisualConflict("The art director is writing this slot's scene; wait for it to finish")
    if _in_flight(session, proposal.id, key):  # the panel locks its button, but an MCP client could stack paid jobs
        raise VisualConflict("New images for this slot are still being generated; wait for them to finish")
    if credits_exhausted():  # likewise before any config or scene write: nothing is queued for an account Comfy just refused
        raise VisualConflict(CREDITS_MESSAGE)
    cfg = _config(session)
    if actor != "owner":
        _require_budget(session, proposal.id, key)
    row = slot_row(session, proposal.id, key)
    if scene is not None:
        problems = guard.check_scene(scene, session.get(Client, proposal.client_id))
        if problems:
            raise VisualRejected("; ".join(problems))
        row.scene = " ".join(scene.split())
    if not row.scene:
        raise VisualRejected("Say what the cover shows first")
    row.skipped = False
    row.updated_at = _now()
    if actor == "owner":  # only after every check passed: a refused owner action leaves the row alone
        row.owner_reset_at = row.updated_at
    queued = queue_candidates(session, proposal.id, key, row.scene, cfg)
    session.commit()
    return queued


def retry_cover(session, proposal, *, scene: str | None = None) -> list[ProposalVisualCandidate]:
    """Queue a new cover batch from the judge's revised scene (or a guarded override). Never automatic: nothing reads
    cover_judge_auto_retry yet, it is the switch for a later go-ahead. A retry never resets the budget; only an owner
    action in the UI does. Refused (409) with no scene, a batch in flight, a review running, an owner or agent pick,
    a skipped cover or a used budget."""
    key = JUDGE_SLOT
    _require_draft(proposal)
    _require_covers(proposal)
    _require_standard(session, proposal)
    _require_no_review(session, proposal)
    if _covered(session, proposal.id, key) or _in_flight(session, proposal.id, key):
        raise VisualConflict("New images for this slot are still being generated; wait for them to finish")
    row = slot_row(session, proposal.id, key)
    if protected_pick(row):
        raise VisualConflict("The cover already has an explicit pick; clear it to retry")
    if row.skipped:
        raise VisualConflict("The cover is skipped")
    if credits_exhausted():
        raise VisualConflict(CREDITS_MESSAGE)
    if scene is not None:
        problems = guard.check_scene(scene, session.get(Client, proposal.client_id))
        if problems:
            raise VisualRejected("; ".join(problems))
        text = " ".join(scene.split())
    else:
        latest = latest_judgement(session, proposal.id, key)
        text = latest.revised_scene if latest is not None and latest.status == "rejected" else None
        if not text:
            raise VisualConflict("No revised scene to retry with; the judge has not rejected a batch with one")
    cfg = _config(session)
    _require_budget(session, proposal.id, key)
    row.scene = text
    row.updated_at = _now()
    queued = queue_candidates(session, proposal.id, key, text, cfg)
    session.commit()
    return queued


def update_slot(session, proposal, key: str, *, scene=UNSET, caption=UNSET, skipped=UNSET, look=UNSET,
                actor: str = "agent") -> ProposalVisualSlot:
    """Edit the scene, the caption or the proposal's own look (empty: the workspace's look again), or skip the slot. The owner's skip is "No cover": it also clears the pick, so the picture
    leaves the documents (an agent's leaves a pick in place)."""
    slot = _require_active(key)
    _require_draft(proposal)
    if (scene is not UNSET or caption is not UNSET) and _covered(session, proposal.id, key):
        raise VisualConflict("The art director is writing this slot's scene; wait for it to finish")
    problems: list[str] = []
    if scene is not UNSET:
        problems += guard.check_scene(scene, session.get(Client, proposal.client_id))
    if caption is not UNSET:
        if slot.kind != "concept":
            raise VisualRejected("Only concept slots have captions")
        problems += guard.check_caption(caption)
    if look is not UNSET:
        look = " ".join((look or "").split())
        problems += guard.check_look(look, session.get(Client, proposal.client_id))
    if problems:
        raise VisualRejected("; ".join(problems))
    if look is not UNSET:
        _save_look(session, proposal, look or None)
    row = slot_row(session, proposal.id, key)
    if scene is not UNSET:
        row.scene = " ".join(scene.split())
    if caption is not UNSET:
        row.caption = " ".join(caption.split())
    if skipped is not UNSET:
        row.skipped = bool(skipped)
        if row.skipped and actor == "owner":
            row.approved_candidate_id = row.picked_by = None
    row.updated_at = _now()
    if actor == "owner":
        row.owner_reset_at = row.updated_at
    session.commit()
    session.refresh(row)
    return row


def pick(session, proposal, key: str, candidate_id, *, picked_by: str = "agent", actor: str | None = None) -> ProposalVisualSlot:
    """Pick a ready candidate (recording who: owner, agent or judge) or clear the pick (candidate_id None). An owner
    pick or clear (actor, which defaults to picked_by) starts a new retry budget and ends the judge's claim on the
    batches that already exist (owner_reset_at); agent and judge actions do not."""
    if candidate_id is None:
        slots.get(key)  # "Clear pick" stays possible on a retired slot an older proposal still holds a pick in
    else:
        _require_active(key)
    _require_draft(proposal)
    row = slot_row(session, proposal.id, key)
    if candidate_id is None:
        row.approved_candidate_id = None
        row.picked_by = None
    else:
        candidate = session.get(ProposalVisualCandidate, candidate_id)
        if candidate is None or candidate.proposal_id != proposal.id or candidate.slot != key:
            raise LookupError("Candidate not found for this slot")
        if candidate.status != "ready":
            raise VisualConflict("Only a ready candidate can be picked")
        row.approved_candidate_id = candidate.id
        row.picked_by = picked_by
        row.skipped = False
    row.updated_at = _now()
    if (actor or picked_by) == "owner":
        row.owner_reset_at = row.updated_at
    session.commit()
    session.refresh(row)
    return row


def candidate_file(session, proposal_id, candidate_id, size: str) -> Path:
    candidate = session.get(ProposalVisualCandidate, candidate_id)
    if candidate is None or candidate.proposal_id != proposal_id or candidate.status != "ready":
        raise LookupError("Image not found")
    name = candidate.preview_file if size == "preview" else candidate.print_file
    proposal = session.get(Proposal, proposal_id)
    path = storage.file_path(proposal_id, name, owner=proposal) if name and proposal else None
    if path is None or not path.is_file():
        raise LookupError("Image not found")
    return path


# --- the cover judge -------------------------------------------------------------------------------------------

JUDGE_SLOT = "cover"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def judge_since(session) -> datetime | None:
    """The judge cut-off (migration 0010's run time); None when the row is missing, and then nothing is judged."""
    state = session.get(CoverJudgeState, 1)
    return _aware(state.since_at) if state is not None and state.since_at is not None else None


def judge_eligible(session, proposal) -> bool:
    """Whether the cover judge may run for this proposal: created at or after the cut-off, visuals apply (switch on,
    standard draft) and cover_judge_enabled. A config the visuals worker cannot load (or an unattested judge) is no."""
    since = judge_since(session)
    if since is None or proposal is None or proposal.created_at is None or _aware(proposal.created_at) < since:
        return False
    if not applies(session, proposal, standard_draft(session, proposal)):
        return False
    try:
        return load_config(session, proposal.organization_id).cover_judge_enabled
    except (ValueError, RuntimeError):
        return False


def latest_judgement(session, proposal_id, key: str) -> ProposalVisualJudgement | None:
    return session.exec(select(ProposalVisualJudgement).where(ProposalVisualJudgement.proposal_id == proposal_id,
                                                              ProposalVisualJudgement.slot == key)
                        .order_by(ProposalVisualJudgement.created_at.desc())).first()


def protected_pick(row: ProposalVisualSlot | None) -> bool:
    """A pick the judge never replaces: the owner's, an agent's, or one from before picked_by existed."""
    return row is not None and row.approved_candidate_id is not None and row.picked_by != "judge"
