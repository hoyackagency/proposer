"""The organization's settings (Unified Settings step 3): read the document, replace one group, read the change history.

Every caller reads; internal pricing is left out for a member or a viewer, and for a key bound to one. A write takes
an owner (a machine key is never one), the whole group object and ``If-Match`` with the version the caller started
from. A stale version is 409 with the current document. History is an owner's.
"""

import re
from uuid import UUID

from fastapi import APIRouter, Body, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from northstar_auth import Principal
from pydantic import BaseModel, ValidationError

from app.api.deps import SessionDep
from app.core.auth import Caller, HistoryReader, Owner, sees_internal_pricing
from app.models import OrgSettingsRow
from app.schemas.org_settings import GROUPS, OrgSettingsRead, SettingsDocument, SettingsEventRead
from app.services.settings_store import VersionConflict, actor_of, ensure_org_row, history, write_group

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
    settings = OrgSettingsRead.model_validate(row.settings)
    if not sees_internal_pricing(principal, request):
        settings.internal_pricing = None
    return SettingsDocument(organization_id=row.organization_id, version=row.version, updated_at=row.updated_at,
                            updated_by=row.updated_by, settings=settings)


def _tagged(response: Response, row: OrgSettingsRow) -> None:
    response.headers["ETag"] = f'"{row.version}"'


def _refusal(status: int, detail: str, code: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "code": code}, status_code=status)


def _invalid_body(error: ValidationError, group: str | None = None) -> RequestValidationError:
    """FastAPI's 422 for the body: each location starts with "body" and names the field within the group."""
    errors = []
    for item in error.errors(include_url=False):
        loc = tuple(item["loc"])
        if group is not None and loc[:1] == (group,):
            loc = loc[1:]
        errors.append({**item, "loc": ("body", *loc)})
    return RequestValidationError(errors)


@router.get("", response_model=SettingsDocument)
def read_settings(request: Request, response: Response, session: SessionDep,
                  principal: Principal | None = Caller) -> SettingsDocument:
    row = ensure_org_row(session, _organization(principal))
    _tagged(response, row)
    return _document(row, principal, request)


@router.get("/history", response_model=list[SettingsEventRead])
def read_settings_history(session: SessionDep, limit: int = Query(50, ge=1, le=200),
                          principal: Principal | None = HistoryReader) -> list[SettingsEventRead]:
    events = history(session, _organization(principal), limit)
    return [SettingsEventRead(version=event.version, at=event.at, actor_id=event.actor_id, actor_name=event.actor_name,
                              group=event.settings_group, changes=event.changes) for event in events]


@router.patch("/{group}", response_model=SettingsDocument, responses={409: {"model": SettingsConflict}})
def update_settings_group(group: str, request: Request, response: Response, session: SessionDep, body: dict = Body(...),
                          if_match: str | None = Header(None), principal: Principal | None = Owner):
    model = GROUPS.get(group)
    if model is None:
        return _refusal(404, f"No settings group {group}.", "unknown_settings_group")
    if if_match is None:
        return _refusal(428, "Send If-Match with the settings version you started from.", "if_match_required")
    version = _VERSION.fullmatch(if_match.strip())
    if version is None:
        return _refusal(400, "If-Match must be a settings version number.", "if_match_invalid")
    try:
        value = model.model_validate(body)
    except ValidationError as error:
        raise _invalid_body(error) from None
    try:
        row = write_group(session, _organization(principal), group, value,
                          expected_version=int(version.group(1) or version.group(2)), actor=actor_of(principal))
    except ValidationError as error:
        raise _invalid_body(error, group) from None
    except VersionConflict as conflict:
        current = _document(conflict.current, principal, request)
        return JSONResponse(SettingsConflict(detail="Someone else changed these settings.",
                                             code="settings_version_conflict", current=current).model_dump(mode="json"),
                            status_code=409)
    _tagged(response, row)
    return _document(row, principal, request)
