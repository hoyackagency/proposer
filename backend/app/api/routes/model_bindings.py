"""Models & review: read every Hermes profile's model, save overrides, and rotate when credentials are saved."""

from fastapi import APIRouter, HTTPException
from sqlmodel import select

from app.api.deps import SessionDep
from app.models.adversarial import ReviewAnswerPass, ReviewPanel
from app.schemas.model_bindings import SaveBindings
from app.services.adversarial.service import ACTIVE
from app.services.model_bindings import BindingsError, list_bindings, save_bindings
from app.services.model_rotation import submit_rotation

router = APIRouter(prefix="/llm", tags=["llm"])


@router.get("/model-bindings")
def get_model_bindings():
    try:
        return list_bindings()
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.put("/model-bindings")
def put_model_bindings(payload: SaveBindings):
    try:
        return save_bindings(payload)
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/model-rotation")
def post_model_rotation(payload: SaveBindings, session: SessionDep):
    """Rotate the named profiles onto one model. Refuses when that provider's credentials are not saved."""
    if _review_running(session):
        raise HTTPException(409, "A review is in progress. Rotate the model after it finishes.")
    try:
        return submit_rotation(payload)
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


def _review_running(session) -> bool:
    panel = session.exec(
        select(ReviewPanel.id).where(
            ReviewPanel.status.in_(tuple(ACTIVE)),
            ReviewPanel.cancel_requested == False,  # noqa: E712
        )
    ).first()
    if panel:
        return True
    return session.exec(
        select(ReviewAnswerPass.id).where(ReviewAnswerPass.status.in_(("queued", "running")))
    ).first() is not None
