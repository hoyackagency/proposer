from uuid import UUID

from fastapi import APIRouter, HTTPException

from app.api.deps import SessionDep
from app.models import Proposal
from app.services.adversarial import service
from app.services.layout import editor

router = APIRouter(prefix="/proposals/{proposal_id}/layout", tags=["layout"])


def _proposal(session, proposal_id: UUID) -> Proposal:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return proposal


@router.post("/prepare", status_code=202)
def prepare_layout(proposal_id: UUID, session: SessionDep) -> dict:
    """Queue the layout kit for the final draft. The export never waits for it; poll GET /layout for the state."""
    _proposal(session, proposal_id)
    if service.review_in_progress(session, proposal_id):
        raise HTTPException(status_code=409, detail=editor.LAYOUT_BUSY)
    try:
        run = editor.enqueue_layout_kit(session, proposal_id, reason="on_demand")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    session.commit()
    return {"run_id": str(run.id), "state": "running"}


@router.get("")
def layout_status(proposal_id: UUID, session: SessionDep) -> dict:
    _proposal(session, proposal_id)
    return editor.kit_status(session, proposal_id)
