from fastapi import APIRouter

from app.api.deps import SessionDep
from app.schemas.company_profile import CompanyProfile
from app.services.company_profile import get_profile, save_profile

router = APIRouter(prefix="/company-profile", tags=["company-profile"])


@router.get("", response_model=CompanyProfile)
def read_company_profile(session: SessionDep) -> CompanyProfile:
    return get_profile(session)


@router.put("", response_model=CompanyProfile)
def replace_company_profile(payload: CompanyProfile, session: SessionDep) -> CompanyProfile:
    return save_profile(session, payload)


@router.get("/export-checks")
def list_export_checks() -> list[dict]:
    from app.services.export_check.checks import REGISTRY

    return [{"id": key, "default": check.default, "description": check.description} for key, check in REGISTRY.items()]
