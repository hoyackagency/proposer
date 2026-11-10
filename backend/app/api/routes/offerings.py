from fastapi import APIRouter, HTTPException

from app.api.deps import SessionDep
from app.models import Campaign
from app.schemas.offering import OfferingCreate, OfferingRead, OfferingUpdate
from app.services import offerings as service

router = APIRouter(prefix="/offerings", tags=["offerings"])

_CAMPAIGN_FIELDS = (
    "id", "name", "description", "philosophy", "voice_and_tone", "win_themes_json", "target_client_profile",
    "default_deliverables_json", "default_exclusions_json", "default_pricing_table_json", "default_pricing_method",
    "default_billing_rate", "variant", "is_active", "created_at", "updated_at",
)


def _read(campaign: Campaign) -> OfferingRead:
    fields = {name: getattr(campaign, name) for name in _CAMPAIGN_FIELDS}
    return OfferingRead(**fields, profile=service.offering_profile(campaign))


@router.get("", response_model=list[OfferingRead])
def list_offerings(session: SessionDep, include_inactive: bool = False) -> list[OfferingRead]:
    return [_read(c) for c in service.list_offerings(session, include_inactive=include_inactive)]


@router.get("/{key}", response_model=OfferingRead)
def get_offering(key: str, session: SessionDep) -> OfferingRead:
    try:
        return _read(service.get_offering(session, key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("", response_model=OfferingRead, status_code=201)
def create_offering(payload: OfferingCreate, session: SessionDep) -> OfferingRead:
    try:
        return _read(service.create_offering(session, payload))
    except service.DuplicateOfferingKey as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.patch("/{key}", response_model=OfferingRead)
def update_offering(key: str, payload: OfferingUpdate, session: SessionDep) -> OfferingRead:
    try:
        return _read(service.update_offering(session, key, payload))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
