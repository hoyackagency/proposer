"""Offering blueprints: saved starting points an organization captures from its templated offerings, and may share."""
from uuid import UUID

from fastapi import APIRouter

from app.api.deps import OfferTemplates, SessionDep
from app.core.auth import Caller, Owner
from app.schemas.offer_template import (OfferingBlueprintCreate, OfferingBlueprintDetail, OfferingBlueprintRead,
                                        OfferingBlueprintUpdate)
from app.services.offer_templates import blueprints
from app.services.settings_store import actor_of

router = APIRouter(prefix="/offering-blueprints", tags=["offering-blueprints"], dependencies=[OfferTemplates])


@router.get("", response_model=list[OfferingBlueprintRead])
def list_offering_blueprints(session: SessionDep, include_archived: bool = False, commercial_template: str | None = None):
    rows = blueprints.list_blueprints(session, include_archived=include_archived, commercial_template=commercial_template)
    return [blueprints.read(session, row) for row in rows]


@router.get("/{blueprint_id}", response_model=OfferingBlueprintDetail)
def get_offering_blueprint(blueprint_id: UUID, session: SessionDep):
    return blueprints.detail(session, blueprints.get_blueprint(session, blueprint_id))


@router.post("", response_model=OfferingBlueprintDetail, status_code=201, dependencies=[Owner])
def create_offering_blueprint(body: OfferingBlueprintCreate, session: SessionDep, principal=Caller):
    row = blueprints.capture(session, offering_key=body.offering_key, name=body.name, description=body.description,
                             industry=body.industry, version=body.version, actor=actor_of(principal).id)
    return blueprints.detail(session, row)


@router.patch("/{blueprint_id}", response_model=OfferingBlueprintRead, dependencies=[Owner])
def update_offering_blueprint(blueprint_id: UUID, body: OfferingBlueprintUpdate, session: SessionDep, principal=Caller):
    return blueprints.read(session, blueprints.update(session, blueprint_id, body, principal))
