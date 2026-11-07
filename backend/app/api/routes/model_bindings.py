"""Models & review: read every Hermes profile's model, and rotate selected profiles onto one model.

A rotation is queued (202 with an id) and applied on the Hermes host; the UI polls its status. There is no route that
saves an override without applying it.
"""

from fastapi import APIRouter, BackgroundTasks, HTTPException
from sqlmodel import Session, select

from app.api.deps import SessionDep
from app.core import db
from app.models.adversarial import ReviewAnswerPass, ReviewPanel
from app.schemas.model_bindings import SaveBindings
from app.services import model_rotation
from app.services.adversarial.service import ACTIVE
from app.services.model_bindings import BindingsError, list_bindings

router = APIRouter(prefix="/llm", tags=["llm"])
REVIEW_RUNNING = "A review is in progress. Rotate the model after it finishes."


@router.get("/model-bindings")
def get_model_bindings():
    try:
        return list_bindings()
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/model-rotation", status_code=202)
def post_model_rotation(payload: SaveBindings, session: SessionDep, background: BackgroundTasks):
    """Queue a rotation of the named profiles onto one model. The host refuses it when that provider's credentials
    are not saved; poll GET /llm/model-rotation/{id} for the outcome."""
    if _review_running(session):
        raise HTTPException(409, REVIEW_RUNNING)
    try:
        request_id, warnings = model_rotation.submit_rotation(payload)
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if model_rotation.gateway_controllable():
        background.add_task(model_rotation.process_directly, _in_flight_now)
    return {"id": request_id, "warnings": warnings}


@router.get("/model-rotation/{request_id}")
def get_model_rotation(request_id: str):
    try:
        return model_rotation.rotation_status(request_id)
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


def _in_flight_now() -> list[str]:
    """Checked again just before a direct apply restarts the gateway, on a session of its own."""
    with Session(db.engine) as session:
        return [REVIEW_RUNNING] if _review_running(session) else []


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
