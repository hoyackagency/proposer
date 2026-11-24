"""The organization's settings (Unified Settings step 3): read the document, replace one group, read the change history.

Every caller reads; internal pricing is left out for a member or a viewer, and for a key bound to one. A write takes
an owner (a machine key is never one), the whole group object and ``If-Match`` with the version the caller started
from. A stale version is 409 with the current document. History is an owner's. ``PUT /settings/identity/logo`` stores
the identity's light or dark logo (a PNG or a script-free SVG) the same way.
"""

import re
from pathlib import PurePath
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, File, Form, Header, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from northstar_auth import Principal
from pydantic import BaseModel, ValidationError

from app.api.deps import SessionDep
from app.core.auth import Caller, HistoryReader, Owner, sees_internal_pricing
from app.models import OrgSettingsRow
from app.schemas.org_settings import GROUPS, OrgSettingsRead, SettingsDocument, SettingsEventRead
from app.services import file_store
from app.services.msa_template_service import NO_MSA, resolve_msa_path
from app.services.settings_store import (
    VersionConflict, actor_of, ensure_org_row, get_org_settings, history, store_logo, write_group,
)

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
    and "none" (no MSA) names no file; the model cannot check (every read validates the stored document)."""
    name = contract.default_msa_template
    if name == NO_MSA or name == get_org_settings(session, organization_id).contract.default_msa_template:
        return None
    if file_store.materialize(resolve_msa_path(name, organization_id)):
        return None
    return RequestValidationError([{"type": "value_error", "loc": ("body", "default_msa_template"),
                                    "msg": f"MSA template {name} does not exist.", "input": name}])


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
    expected = _expected_version(if_match)
    if isinstance(expected, JSONResponse):
        return expected
    try:
        value = model.model_validate(body)
    except ValidationError as error:
        raise _invalid_body(error) from None
    if group == "contract":
        missing = _missing_template(session, _organization(principal), value)
        if missing is not None:
            raise missing
    try:
        row = write_group(session, _organization(principal), group, value, expected_version=expected,
                          actor=actor_of(principal))
    except ValidationError as error:
        raise _invalid_body(error, group) from None
    except VersionConflict as conflict:
        return _conflict(conflict, principal, request)
    _tagged(response, row)
    return _document(row, principal, request)


LOGO_MAX_BYTES = 2_500_000  # a logo must be smaller than this
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_LOGO_TYPE = "The logo must be a PNG or SVG file."
_LOGO_SIZE = "The logo must be smaller than 2.5 MB."
_LOGO_UNSAFE = "The SVG logo may not contain scripts or external references."
# What an SVG logo starts with before its root element: an XML declaration, comments, a doctype, whitespace.
_SVG_PROLOGUE = re.compile(r"\A(?:\s+|<\?xml[^>]*\?>|<!--.*?-->|<!DOCTYPE[^>\[]*(?:\[.*?\])?\s*>)*", re.S | re.I)
_SVG_ROOT = re.compile(r"<svg[\s>/]")
_INTERNAL = r"(?:#|data:)"  # a reference to the document itself or to inline data
_SVG_UNSAFE = re.compile(
    r"<script"  # a script element
    r"|[\s\"'/]on[a-z]+\s*="  # an event-handler attribute (onload=, onclick=, ...)
    r"|javascript:"
    r"|<!ENTITY"  # an entity (an external one reads a file or a URL)
    r"|@import"
    rf"|\b(?:href|src)\s*=\s*(?:\"(?!\s*{_INTERNAL})|'(?!\s*{_INTERNAL})|(?![\"'\s]|{_INTERNAL}))"  # href, xlink:href, src
    rf"|url\(\s*(?:[\"']\s*)?(?!{_INTERNAL}|[\"'\s])",  # a CSS url() that leaves the document
    re.I,
)


def _logo_refusal(suffix: str, content: bytes) -> str | None:
    """Why an uploaded logo is refused (None when it is not): PNG by its eight-byte signature; SVG as UTF-8 whose
    root element is svg and which holds no script, event handler, javascript: link, entity, or reference outside
    the document."""
    if len(content) >= LOGO_MAX_BYTES:
        return _LOGO_SIZE
    if suffix == ".png":
        return None if content.startswith(_PNG_SIGNATURE) else _LOGO_TYPE
    if suffix != ".svg":
        return _LOGO_TYPE
    try:
        text = content.decode("utf-8").lstrip("\ufeff")
    except UnicodeDecodeError:
        return _LOGO_TYPE
    if not _SVG_ROOT.match(text, _SVG_PROLOGUE.match(text).end()):
        return _LOGO_TYPE
    return _LOGO_UNSAFE if _SVG_UNSAFE.search(text) else None


@router.put("/identity/logo", response_model=SettingsDocument, responses={409: {"model": SettingsConflict}})
def upload_identity_logo(request: Request, response: Response, session: SessionDep,
                         variant: Literal["light", "dark"] = Form(...), logo: UploadFile = File(...),
                         if_match: str | None = Header(None), principal: Principal | None = Owner):
    """Stores the identity's light or dark logo: a PNG or SVG smaller than 2.5 MB, under the organization's id. One
    version and one identity event; a stale If-Match is 409 with the current document."""
    expected = _expected_version(if_match)
    if isinstance(expected, JSONResponse):
        return expected
    suffix = PurePath(logo.filename or "").suffix.lower()
    content = logo.file.read(LOGO_MAX_BYTES)  # at most the limit: a longer file is refused as too large
    refusal = _logo_refusal(suffix, content)
    if refusal is not None:
        code = {_LOGO_SIZE: "logo_too_large", _LOGO_UNSAFE: "logo_unsafe"}.get(refusal, "logo_type")
        return _refusal(400, refusal, code)
    try:
        row = store_logo(session, organization_id=_organization(principal), variant=variant, content=content,
                         suffix=suffix, actor=actor_of(principal), expected_version=expected)
    except VersionConflict as conflict:
        return _conflict(conflict, principal, request)
    except file_store.StorageError:
        return _refusal(502, "The logo could not be stored; try again.", "logo_storage_failed")
    _tagged(response, row)
    return _document(row, principal, request)
