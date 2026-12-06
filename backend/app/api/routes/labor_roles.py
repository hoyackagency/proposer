"""Labor roles. Owners write; the cost fields are shown only to a caller who sees internal pricing."""
from uuid import UUID

from fastapi import APIRouter, Request

from app.api.deps import OfferTemplates, SessionDep
from app.core.auth import Caller, Owner, sees_internal_pricing
from app.models.offer_template import LaborRole
from app.schemas.offer_template import LaborRoleCreate, LaborRoleRead, LaborRoleUpdate
from app.services.offer_templates import labor_roles

router = APIRouter(prefix="/labor-roles", tags=["labor-roles"], dependencies=[OfferTemplates])

_INTERNAL = ("hourly_cost", "annual_loaded_cost", "annual_paid_hours", "productive_utilization", "effective_hourly_cost")


def _read(role: LaborRole, internal: bool) -> dict:
    data = {**role.model_dump(exclude={"organization_id"}), "effective_hourly_cost": labor_roles.effective_hourly_cost(role)}
    if not internal:
        data.update({name: None for name in _INTERNAL})
    return data


@router.get("", response_model=list[LaborRoleRead])
def list_labor_roles(session: SessionDep, request: Request, principal=Caller):
    internal = sees_internal_pricing(principal, request)
    return [_read(role, internal) for role in labor_roles.list_roles(session)]


@router.post("", response_model=LaborRoleRead, status_code=201, dependencies=[Owner])
def create_labor_role(body: LaborRoleCreate, session: SessionDep):
    return _read(labor_roles.create_role(session, body), True)


@router.get("/{role_id}", response_model=LaborRoleRead)
def get_labor_role(role_id: UUID, session: SessionDep, request: Request, principal=Caller):
    return _read(labor_roles.get_role(session, role_id), sees_internal_pricing(principal, request))


@router.patch("/{role_id}", response_model=LaborRoleRead, dependencies=[Owner])
def update_labor_role(role_id: UUID, body: LaborRoleUpdate, session: SessionDep):
    return _read(labor_roles.update_role(session, role_id, body), True)
