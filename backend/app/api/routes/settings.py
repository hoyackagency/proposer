"""The organization's settings (Unified Settings step 3): read the document, replace one group, read the change history.

Every caller reads; internal pricing is left out for a member or a viewer, and for a key bound to one. A write takes
an owner (a machine key is never one), the whole group object and ``If-Match`` with the version the caller started
from. A stale version is 409 with the current document. History is an owner's. ``PUT /settings/identity/logo`` stores
the identity's light or dark logo (a PNG; an SVG is refused) the same way.
"""

import re
from pathlib import PurePath
from typing import Literal
from uuid import UUID

from app.api.deps import SessionDep
from app.core import plan_features
from app.core.auth import Caller, HistoryReader, Owner, sees_internal_pricing
from app.core.config import get_settings
from app.models import OrgSettingsRow
from app.schemas.estimation_method import EstimationMethod
from app.schemas.org_settings import (
    SENT_GROUPS,
    TYPED_PRICES,
    OrgSettingsRead,
    SettingsDocument,
    SettingsEventRead,
    VisualsSettings,
)
from app.services import contract_library, file_store
from app.services.image_guard import LOGO_MAX_BYTES, ImageRejected, logo_png
from app.services.msa_template_service import NO_MSA
from app.services.org_settings_seed import signature_visuals
from app.services.settings_store import (
    VersionConflict,
    actor_of,
    default_visual_preset,
    ensure_org_row,
    get_org_settings,
    resolved_settings,
    shown_history,
    store_logo,
    write_group,
)
from app.services.setup_fill import batch, decide
from app.services.visuals.prompts import SAMPLE_SCENE
from app.services.visuals.service import UNAVAILABLE
from fastapi import (
    APIRouter,
    Body,
    File,
    Form,
    Header,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from northstar_auth import Principal
from pydantic import BaseModel, ValidationError

router = APIRouter(prefix="/settings", tags=["settings"])

_VERSION = re.compile(r'(?:W/)?"(\d+)"|(\d+)')  # W/"7", "7" or 7


class SettingsConflict(BaseModel):
    """The 409 of a write that started from a stale version: the document as it is now."""

    detail: str
    code: str
    current: SettingsDocument


def _organization(principal: Principal | None) -> UUID | None:
    return principal.organization_id if principal else None


def _document(row: OrgSettingsRow, principal: Principal | None, request: Request) -> SettingsDocument:
    settings = OrgSettingsRead.model_validate(resolved_settings(row), from_attributes=True)
    if not sees_internal_pricing(principal, request):
        settings.internal_pricing = None
    return SettingsDocument(organization_id=row.organization_id, version=row.version, updated_at=row.updated_at,
                            updated_by=row.updated_by, settings=settings)


def _tagged(response: Response, row: OrgSettingsRow) -> None:
    response.headers["ETag"] = f'"{row.version}"'


def _refusal(status: int, detail: str, code: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "code": code}, status_code=status)


def _expected_version(if_match: str | None) -> int | JSONResponse:
    """The version If-Match names, or the refusal: 428 without it, 400 for one that is not a version."""
    if if_match is None:
        return _refusal(428, "Send If-Match with the settings version you started from.", "if_match_required")
    version = _VERSION.fullmatch(if_match.strip())
    if version is None:
        return _refusal(400, "If-Match must be a settings version number.", "if_match_invalid")
    return int(version.group(1) or version.group(2))


def _conflict(conflict: VersionConflict, principal: Principal | None, request: Request) -> JSONResponse:
    current = _document(conflict.current, principal, request)
    return JSONResponse(SettingsConflict(detail="Someone else changed these settings.",
                                         code="settings_version_conflict", current=current).model_dump(mode="json"),
                        status_code=409)


def _invalid_body(error: ValidationError, group: str | None = None) -> RequestValidationError:
    """FastAPI's 422 for the body: each location starts with "body" and names the field within the group."""
    errors = []
    for item in error.errors(include_url=False):
        loc = tuple(item["loc"])
        if group is not None and loc[:1] == (group,):
            loc = loc[1:]
        errors.append({**item, "loc": ("body", *loc)})
    return RequestValidationError(errors)


def _missing_template(session, organization_id: UUID | None, contract) -> RequestValidationError | None:
    """The 422 for a default MSA template that does not exist. Only a name that differs from the stored one is checked,
    and "none" (no MSA) names no file; the model cannot check (every read validates the stored document). A library
    contract's frozen file name exists with no bucket call (``contract_library.contract_exists``)."""
    name = contract.default_msa_template
    if name == NO_MSA or name == get_org_settings(session, organization_id).contract.default_msa_template:
        return None
    if contract_library.contract_exists(session, organization_id, name):
        return None
    return RequestValidationError([{"type": "value_error", "loc": ("body", "default_msa_template"),
                                    "msg": f"MSA template {name} does not exist.", "input": name}])


def _include_default(session, organization_id: UUID | None, name: str) -> None:
    """Keeps the contract library's "included on new proposals" flags in step with a changed default MSA template:
    the MSA-kind contract with that file name is included and every other MSA-kind contract is not ("none" includes
    none). Contracts of other kinds are untouched; a workspace with no library contracts has nothing to change."""
    from app.models import ContractTemplate
    from app.schemas.contract import ContractUpdate
    from sqlmodel import select

    column = ContractTemplate.organization_id
    rows = session.exec(select(ContractTemplate).where(
        column.is_(None) if organization_id is None else column == organization_id,
        ContractTemplate.kind == "msa", ContractTemplate.archived_at.is_(None))).all()
    for row in rows:
        wanted = name != NO_MSA and row.filename == name
        if row.include_by_default != wanted:
            contract_library.update_contract(session, row, ContractUpdate(include_by_default=wanted))


@router.get("", response_model=SettingsDocument)
def read_settings(request: Request, response: Response, session: SessionDep,
                  principal: Principal | None = Caller) -> SettingsDocument:
    row = ensure_org_row(session, _organization(principal))
    _tagged(response, row)
    return _document(row, principal, request)


class SamplesOff(BaseModel):
    """Why this caller can make no sample picture: the one reason that applies, and the sentence for it."""

    reason: Literal["service", "plan", "owner"]
    text: str


SAMPLES_OFF = {
    "service": UNAVAILABLE,
    "plan": "Your plan does not include cover artwork.",
    "owner": "Only a workspace owner can make a sample.",
}


class VisualPresets(BaseModel):
    signature: VisualsSettings
    neutral: VisualsSettings
    default_preset: Literal["signature", "neutral"]
    signature_name: str
    sample_scene: str
    samples_enabled: bool
    samples_off: SamplesOff | None


@router.get("/visuals/presets", response_model=VisualPresets)
def read_visual_presets(response: Response, principal: Principal | None = Caller) -> VisualPresets:
    """Built-in cover styles and sample availability. `samples_enabled` is the workspace's (the service and the plan);
    `samples_off` is the caller's: it also covers someone who is not an owner. Only the owner's workspace sees the
    signature style under the owner's name."""
    response.headers["Cache-Control"] = "private, no-store"
    organization_id = _organization(principal)
    default_preset = default_visual_preset(organization_id)
    service_on, covers = get_settings().visuals_worker_enabled, plan_features.allows(organization_id, plan_features.COVERS)
    owner = principal is None or (principal.via != "api_key" and principal.role == "owner")
    # The service first: a better plan or another role would not help while it is off.
    off = "service" if not service_on else "plan" if not covers else "owner" if not owner else None
    return VisualPresets(
        signature=signature_visuals(), neutral=VisualsSettings(),
        default_preset=default_preset, sample_scene=SAMPLE_SCENE,
        signature_name="Hoyack Signature" if default_preset == "signature" else "Signature",
        samples_enabled=service_on and covers,
        samples_off=SamplesOff(reason=off, text=SAMPLES_OFF[off]) if off else None,
    )


@router.get("/history", response_model=list[SettingsEventRead])
def read_settings_history(session: SessionDep, limit: int = Query(50, ge=1, le=200),
                          principal: Principal | None = HistoryReader) -> list[SettingsEventRead]:
    return [SettingsEventRead(version=event.version, at=event.at, actor_id=event.actor_id, actor_name=event.actor_name,
                              group=group, changes=changes)
            for event, group, changes in shown_history(session, _organization(principal), limit)]


@router.patch("/{group}", response_model=SettingsDocument, responses={409: {"model": SettingsConflict}})
def update_settings_group(group: str, request: Request, response: Response, session: SessionDep, body: dict = Body(...),
                          if_match: str | None = Header(None), principal: Principal | None = Owner):
    model = SENT_GROUPS.get(group)
    if model is None:
        return _refusal(404, f"No settings group {group}.", "unknown_settings_group")
    expected = _expected_version(if_match)
    if isinstance(expected, JSONResponse):
        return expected
    try:
        value = model.model_validate(body)
    except ValidationError as error:
        raise _invalid_body(error) from None
    previous_default = None
    first_rate = (group == "commercial" and value.default_billing_rate is not None
                  and get_org_settings(session, _organization(principal)).commercial.default_billing_rate is None)
    # "I type the prices" answers the same question, so the services that waited for a rate are saved with it too.
    first_rate = first_rate or group == "estimation" and value.default == TYPED_PRICES
    if group == "contract":
        missing = _missing_template(session, _organization(principal), value)
        if missing is not None:
            raise missing
        previous_default = get_org_settings(session, _organization(principal)).contract.default_msa_template
    try:
        row = write_group(session, _organization(principal), group, value, expected_version=expected,
                          actor=actor_of(principal))
    except ValidationError as error:
        raise _invalid_body(error, group) from None
    except VersionConflict as conflict:
        return _conflict(conflict, principal, request)
    if group == "contract" and value.default_msa_template != previous_default:
        _include_default(session, _organization(principal), value.default_msa_template)
    if first_rate:
        decide.rate_given(session, batch.last_read(session), principal)
    _tagged(response, row)
    return _document(row, principal, request)


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_LOGO_TYPE = "The logo must be a PNG file."
_LOGO_SIZE = "The logo must be smaller than 2.5 MB."
_LOGO_SVG = "SVG logos are not accepted; upload the logo as a PNG file."


def _logo_refusal(suffix: str, content: bytes) -> tuple[int, str, str] | None:
    """Why an uploaded logo is refused, as (status, detail, code); None when it is not. Only a PNG (by its eight-byte
    signature) is accepted. An SVG is refused outright (415): a pattern check over SVG markup can be bypassed (entity
    encoding, namespace prefixes, animation elements), and no hardened XML parser is a backend dependency to
    parse-and-rebuild one safely."""
    if len(content) >= LOGO_MAX_BYTES:
        return 400, _LOGO_SIZE, "logo_too_large"
    if suffix == ".svg" or content.lstrip(b"\xef\xbb\xbf \t\r\n")[:5].lower() in (b"<?xml", b"<svg ", b"<svg>"):
        return 415, _LOGO_SVG, "logo_svg_unsupported"
    if suffix == ".png" and content.startswith(_PNG_SIGNATURE):
        return None
    return 400, _LOGO_TYPE, "logo_type"


@router.put("/identity/logo", response_model=SettingsDocument, responses={409: {"model": SettingsConflict}})
def upload_identity_logo(request: Request, response: Response, session: SessionDep,
                         variant: Literal["light", "dark"] = Form(...), logo: UploadFile = File(...),
                         if_match: str | None = Header(None), principal: Principal | None = Owner):
    """Stores the identity's light or dark logo: a PNG smaller than 2.5 MB (an SVG is 415), under the organization's id. One
    version and one identity event; a stale If-Match is 409 with the current document."""
    expected = _expected_version(if_match)
    if isinstance(expected, JSONResponse):
        return expected
    suffix = PurePath(logo.filename or "").suffix.lower()
    content = logo.file.read(LOGO_MAX_BYTES)  # at most the limit: a longer file is refused as too large
    refusal = _logo_refusal(suffix, content)
    if refusal is not None:
        return _refusal(*refusal)
    try:
        content = logo_png(content)
    except ImageRejected:
        return _refusal(400, "Upload a readable PNG no larger than 16,777,216 pixels.", "logo_type")
    try:
        row = store_logo(session, organization_id=_organization(principal), variant=variant, content=content,
                         suffix=suffix, actor=actor_of(principal), expected_version=expected)
    except VersionConflict as conflict:
        return _conflict(conflict, principal, request)
    except file_store.StorageError:
        return _refusal(502, "The logo could not be stored; try again.", "logo_storage_failed")
    _tagged(response, row)
    return _document(row, principal, request)


@router.get("/estimation/ready", response_model=list[EstimationMethod])
def ready_estimation_methods():
    """The methods a workspace can start from. Using one saves the workspace's own copy; these never change."""
    from app.services.estimates.methods import READY

    return READY
