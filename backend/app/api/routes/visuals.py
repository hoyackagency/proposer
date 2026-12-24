"""WS5 visuals: state, generation, scene edits, picks and image files.

One slot is active, the cover. The retired slot keys older proposals still hold are listed in the state with
`legacy: true` and are read-only: a regenerate, a scene edit, a skip or a pick of a candidate on one is a 409
(service.VisualConflict); clearing its pick stays allowed. An unknown key is a 404."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.api.deps import SessionDep
from app.core.plan_features import FeatureNotInPlan
from app.models.proposal import Proposal
from app.services.visuals import service

router = APIRouter(tags=["visuals"])


# Who acts. Proposer has no auth, so the field is self-declared and fails closed: a body that omits it is an agent, which
# counts against the cover retry budget and never resets it. The panel sends "owner" explicitly.
Actor = Literal["owner", "agent"]


class GenerateBody(BaseModel):
    actor: Actor = "agent"


class RegenerateBody(BaseModel):
    scene: str | None = None
    actor: Actor = "agent"


class RetryBody(BaseModel):
    scene: str | None = None


class SlotUpdate(BaseModel):
    scene: str | None = None
    caption: str | None = None
    skipped: bool | None = None
    look: str | None = None  # the cover's look for this proposal alone; null or empty: the workspace's look
    actor: Actor = "agent"


class PickBody(BaseModel):
    candidate_id: UUID | None = None
    actor: Actor = "agent"


def _proposal(session, proposal_id: UUID) -> Proposal:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return proposal


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FeatureNotInPlan as exc:  # graphical covers are a Founder Edition feature: 403, or 402 for a failed payment
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc
    except service.VisualConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.VisualRejected as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/proposals/{proposal_id}/visuals")
def get_visuals(proposal_id: UUID, session: SessionDep) -> dict:
    return service.state(session, _proposal(session, proposal_id))


@router.post("/proposals/{proposal_id}/visuals/generate")
def generate_visuals(proposal_id: UUID, session: SessionDep, body: GenerateBody | None = None) -> dict:
    """Queue the art director. A body-less call is an agent's: on a judge-eligible proposal it is a 409 once the cover's
    retry budget is used. The owner's Generate (actor "owner") is never refused for budget and starts a new one."""
    proposal = _proposal(session, proposal_id)
    _call(service.start_generation, session, proposal, (body or GenerateBody()).actor)
    return service.state(session, proposal)


@router.post("/proposals/{proposal_id}/visuals/cover/retry")
def retry_cover(proposal_id: UUID, body: RetryBody, session: SessionDep) -> dict:
    """Queue a new cover batch from the judge's revised scene (or `scene`, guarded). Paid image generation, never
    automatic. 409 with no scene, a batch in flight, a review running, an explicit pick or a used budget."""
    proposal = _proposal(session, proposal_id)
    _call(service.retry_cover, session, proposal, scene=body.scene)
    return service.state(session, proposal)


@router.post("/proposals/{proposal_id}/visuals/{slot}/regenerate")
def regenerate_visual(proposal_id: UUID, slot: str, body: RegenerateBody, session: SessionDep) -> dict:
    proposal = _proposal(session, proposal_id)
    _call(service.regenerate, session, proposal, slot, body.scene, body.actor)
    return service.state(session, proposal)


@router.put("/proposals/{proposal_id}/visuals/{slot}")
def update_visual_slot(proposal_id: UUID, slot: str, body: SlotUpdate, session: SessionDep) -> dict:
    proposal = _proposal(session, proposal_id)
    changes = {name: getattr(body, name) for name in body.model_fields_set}
    _call(service.update_slot, session, proposal, slot, **changes)
    return service.state(session, proposal)


@router.post("/proposals/{proposal_id}/visuals/{slot}/pick")
def pick_visual(proposal_id: UUID, slot: str, body: PickBody, session: SessionDep) -> dict:
    """Pick a ready candidate or clear the pick. `actor` (agent when omitted) is recorded as picked_by; an owner pick or clear
    starts a new cover retry budget."""
    proposal = _proposal(session, proposal_id)
    _call(service.pick, session, proposal, slot, body.candidate_id, picked_by=body.actor, actor=body.actor)
    return service.state(session, proposal)


@router.get("/proposals/{proposal_id}/visuals/candidates/{candidate_id}/image")
def visual_image(proposal_id: UUID, candidate_id: UUID, session: SessionDep,
                 size: Literal["preview", "print"] = "preview") -> FileResponse:
    path = _call(service.candidate_file, session, proposal_id, candidate_id, size)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
