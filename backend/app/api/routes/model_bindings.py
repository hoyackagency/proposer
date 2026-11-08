"""Models & review: read every Hermes profile's model, rotate selected profiles onto one model, or apply a preset.

A rotation is queued (202 with an id) and applied on the Hermes host; the UI polls its status. There is no route that
saves an override without applying it.
"""

from fastapi import APIRouter, BackgroundTasks, HTTPException
from sqlmodel import Session

from app.api.deps import SessionDep
from app.core import db
from app.schemas.model_bindings import ApplyPreset, SaveBindings
from app.services import llm_in_flight, model_rotation
from app.services.model_bindings import BindingsError, list_bindings

router = APIRouter(prefix="/llm", tags=["llm"])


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
    busy = llm_in_flight.in_flight(session)
    if busy:
        raise HTTPException(409, llm_in_flight.busy_message(busy))
    try:
        request_id, warnings = model_rotation.submit_rotation(payload)
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if model_rotation.gateway_controllable():
        background.add_task(model_rotation.process_directly, _in_flight_now)
    return {"id": request_id, "warnings": warnings}


@router.get("/model-presets")
def get_model_presets():
    """The declared presets, what each would change now, the one in place exactly (or null) and the closest."""
    try:
        return model_rotation.list_presets()
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/model-presets/apply", status_code=202)
def post_model_preset(payload: ApplyPreset, session: SessionDep, background: BackgroundTasks):
    """Queue a preset as one rotation; the host resolves it. Poll GET /llm/model-rotation/{id} for the outcome."""
    busy = llm_in_flight.in_flight(session)
    if busy:
        raise HTTPException(409, llm_in_flight.busy_message(busy))
    try:
        request_id = model_rotation.submit_preset(payload)
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if model_rotation.gateway_controllable():
        background.add_task(model_rotation.process_directly, _in_flight_now)
    return {"id": request_id}


@router.get("/model-rotation/{request_id}")
def get_model_rotation(request_id: str):
    try:
        return model_rotation.rotation_status(request_id)
    except BindingsError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/in-flight")
def get_in_flight(session: SessionDep):
    """LLM work a gateway restart would cut. The Hermes host asks this before it applies a rotation."""
    return {"in_flight": llm_in_flight.in_flight(session)}


def _in_flight_now() -> list[str]:
    """Checked again just before a direct apply restarts the gateway, on a session of its own."""
    with Session(db.engine) as session:
        return llm_in_flight.in_flight(session)
