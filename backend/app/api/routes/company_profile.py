from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from northstar_auth import Principal

from app.api.deps import SessionDep
from app.api.routes.settings import _VERSION, SettingsConflict, _document, _refusal
from app.core.auth import Caller, Owner, sees_internal_pricing
from app.schemas.company_profile import CompanyProfile
from app.schemas.org_settings import INTERNAL_PROFILE_FIELDS, PROFILE_TERMS_NOT_HOURLY
from app.services.company_profile import get_profile
from app.services.settings_store import VersionConflict, actor_of, write_profile

router = APIRouter(prefix="/company-profile", tags=["company-profile"])


@router.get("", response_model=CompanyProfile)
def read_company_profile(request: Request, session: SessionDep, principal: Principal | None = Caller):
    """The organization's profile, read from its settings without writing. A member or a viewer gets no internal pricing."""
    profile = get_profile(session, principal.organization_id if principal else None)
    if sees_internal_pricing(principal, request):
        return profile
    return JSONResponse(profile.model_dump(mode="json", exclude=INTERNAL_PROFILE_FIELDS))


@router.put("", response_model=CompanyProfile)
def replace_company_profile(payload: CompanyProfile, request: Request, session: SessionDep,
                            if_match: str | None = Header(None), principal: Principal | None = Owner):
    """Replaces the whole profile as one settings version. A stale If-Match is the 409 of PATCH /settings/{group}.
    The profile's default_payment_terms is the organization's hourly terms: another type is refused with a 422."""
    expected = None
    if if_match is not None:
        version = _VERSION.fullmatch(if_match.strip())
        if version is None:
            return _refusal(400, "If-Match must be a settings version number.", "if_match_invalid")
        expected = int(version.group(1) or version.group(2))
    organization = principal.organization_id if principal else None
    if payload.default_payment_terms is not None and payload.default_payment_terms.type != "deposit_monthly":
        # The profile's default terms are the organization's hourly terms; other methods have their own in Settings.
        return _refusal(422, PROFILE_TERMS_NOT_HOURLY, "default_payment_terms_not_hourly")
    try:
        write_profile(session, organization, payload, expected_version=expected, actor=actor_of(principal))
    except VersionConflict as conflict:
        body = SettingsConflict(detail="Someone else changed these settings.", code="settings_version_conflict",
                                current=_document(conflict.current, principal, request))
        return JSONResponse(body.model_dump(mode="json"), status_code=409)
    return get_profile(session, organization)


@router.get("/export-checks")
def list_export_checks() -> list[dict]:
    from app.services.export_check.checks import REGISTRY

    return [{"id": key, "default": check.default, "description": check.description} for key, check in REGISTRY.items()]
