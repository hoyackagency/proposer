"""WS5 visuals: state, generation, scene edits, picks (UI only) and image files.

One slot is active, the cover. The retired slot keys older proposals still hold are listed in the state with
`legacy: true` and are read-only: a regenerate, a scene edit, a skip or a pick of a candidate on one is a 409
(service.VisualConflict); clearing its pick stays allowed. An unknown key is a 404."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.api.deps import SessionDep
from app.models.proposal import Proposal
from app.services.visuals import service

router = APIRouter(tags=["visuals"])


class RegenerateBody(BaseModel):
    scene: str | None = None


class SlotUpdate(BaseModel):
    scene: str | None = None
    caption: str | None = None
    skipped: bool | None = None


class PickBody(BaseModel):
    candidate_id: UUID | None = None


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
    except service.VisualConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except service.VisualRejected as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/proposals/{proposal_id}/visuals")
def get_visuals(proposal_id: UUID, session: SessionDep) -> dict:
    return service.state(session, _proposal(session, proposal_id))


@router.post("/proposals/{proposal_id}/visuals/generate")
def generate_visuals(proposal_id: UUID, session: SessionDep) -> dict:
    proposal = _proposal(session, proposal_id)
    _call(service.start_generation, session, proposal)
    return service.state(session, proposal)


@router.post("/proposals/{proposal_id}/visuals/{slot}/regenerate")
def regenerate_visual(proposal_id: UUID, slot: str, body: RegenerateBody, session: SessionDep) -> dict:
    proposal = _proposal(session, proposal_id)
    _call(service.regenerate, session, proposal, slot, body.scene)
    return service.state(session, proposal)


@router.put("/proposals/{proposal_id}/visuals/{slot}")
def update_visual_slot(proposal_id: UUID, slot: str, body: SlotUpdate, session: SessionDep) -> dict:
    proposal = _proposal(session, proposal_id)
    changes = {name: getattr(body, name) for name in body.model_fields_set}
    _call(service.update_slot, session, proposal, slot, **changes)
    return service.state(session, proposal)


@router.post("/proposals/{proposal_id}/visuals/{slot}/pick")
def pick_visual(proposal_id: UUID, slot: str, body: PickBody, session: SessionDep) -> dict:
    """UI only: the MCP server deliberately has no pick tool, so a person always looks at the images."""
    proposal = _proposal(session, proposal_id)
    _call(service.pick, session, proposal, slot, body.candidate_id)
    return service.state(session, proposal)


@router.get("/proposals/{proposal_id}/visuals/candidates/{candidate_id}/image")
def visual_image(proposal_id: UUID, candidate_id: UUID, session: SessionDep,
                 size: Literal["preview", "print"] = "preview") -> FileResponse:
    path = _call(service.candidate_file, session, proposal_id, candidate_id, size)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
