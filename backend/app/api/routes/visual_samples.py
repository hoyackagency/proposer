"""A single owner-requested image from unsaved style settings. No proposal or settings write."""

import base64
import hashlib
import logging
from datetime import UTC
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request, Response
from northstar_auth import Principal
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.api.deps import SessionDep
from app.core import plan_features
from app.core.auth import Owner
from app.core.config import get_settings
from app.models import VisualSample
from app.services.company_profile import printed_identity
from app.services.visuals import guard, prompts, samples, service
from app.services.visuals.comfy import uses_gemini
from app.services.visuals.config import load_renderer_config

router = APIRouter(prefix="/settings/visuals/samples", tags=["settings"])
DESKTOP = UUID(int=0)
LOG = logging.getLogger(__name__)


class VisualSampleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    style_prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]
    scene_direction: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    scene: Annotated[str, StringConstraints(strip_whitespace=True, min_length=guard.SCENE_MIN, max_length=guard.SCENE_MAX)]


class VisualSampleRead(BaseModel):
    id: UUID
    status: Literal["queued", "running", "ready", "failed"]
    image: str | None = None
    error: str | None = None


def _scope(principal, request, response):
    response.headers["Cache-Control"] = "private, no-store"
    if principal is None:
        return DESKTOP, DESKTOP
    member = getattr(request.state, "membership_id", None)
    if principal.via == "api_key" or not member:
        raise HTTPException(403, "Sign in as a workspace owner to preview cover artwork.")
    return principal.organization_id, member


def _read(row):
    # SQLite returns naive UTC datetimes. Enforce expiration even between sweeps.
    created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
    if created <= samples.now() - samples.RETENTION:
        return VisualSampleRead(id=row.id, status="failed", error=samples.EXPIRED)
    image = "data:image/jpeg;base64," + base64.b64encode(row.image).decode("ascii") if row.image else None
    return VisualSampleRead(id=row.id, status=row.status, image=image, error=row.error)


@router.post("", response_model=VisualSampleRead)
def create_visual_sample(body: VisualSampleCreate, session: SessionDep, request: Request, response: Response,
                         idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")], principal: Principal | None = Owner):
    org, member = _scope(principal, request, response)
    workspace = principal.organization_id if principal else None
    try:
        plan_features.require(workspace, plan_features.COVERS)
    except plan_features.FeatureNotInPlan as exc:
        raise HTTPException(exc.status_code, detail=exc.detail()) from exc

    fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    lookup = select(VisualSample).where(VisualSample.organization_id == org, VisualSample.membership_id == member,
                                        VisualSample.request_key == idempotency_key)

    def replay(row):
        if row.fingerprint != fingerprint:
            raise HTTPException(409, "This request key was already used for a different sample.")
        return _read(row)

    if existing := session.exec(lookup).first():
        return replay(existing)
    if not get_settings().visuals_worker_enabled:
        raise HTTPException(503, service.UNAVAILABLE)
    if service.credits_exhausted():
        raise HTTPException(409, service.CREDITS_MESSAGE)
    identity = printed_identity(session, workspace)
    if guard.check_scene(body.scene, None, workspace=identity):
        raise HTTPException(422, "Describe a fictional scene without company names, digits, quotes, email or web addresses.")
    try:
        model = service.image_model(load_renderer_config(session))
    except (RuntimeError, ValueError) as exc:
        LOG.warning("Visual sample refused: %s", exc)
        raise HTTPException(503, service.UNAVAILABLE) from exc
    prompt = prompts.build("cover", body.scene, body.style_prompt, qwen=not uses_gemini(model),
                           scene_direction=body.scene_direction)
    row = VisualSample(organization_id=org, membership_id=member, request_key=idempotency_key,
                       model=model, prompt=prompt, fingerprint=fingerprint)
    session.add(row)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        if existing := session.exec(lookup).first():
            return replay(existing)
        raise HTTPException(409, "A sample is already being generated. Wait until it finishes.") from None
    return _read(row)


@router.get("/{sample_id}", response_model=VisualSampleRead)
def read_visual_sample(sample_id: UUID, session: SessionDep, request: Request, response: Response,
                       principal: Principal | None = Owner):
    org, member = _scope(principal, request, response)
    row = session.exec(select(VisualSample).where(VisualSample.id == sample_id, VisualSample.organization_id == org,
                                                   VisualSample.membership_id == member)).first()
    if row is None:
        raise HTTPException(404, "Sample not found or expired.")
    return _read(row)
