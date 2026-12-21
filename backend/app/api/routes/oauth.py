"""The authenticated MCP gateway speaks OAuth. Only interactive users can consent or manage grants."""
import json
from datetime import datetime
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from northstar_auth import Principal
from pydantic import BaseModel, ConfigDict, StrictBool

from app.api.deps import SessionDep
from app.core.auth import Caller
from app.core.config import get_settings
from app.models import OAuthClient
from app.services import oauth_server as oauth

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_MAX_BYTES = 16 * 1024


def gateway(request: Request):
    return oauth.server(request.headers)


Gateway = Depends(gateway)
service_router = APIRouter(prefix="/oauth/as", include_in_schema=False)


def _error(problem):
    headers = dict(_NO_STORE)
    if problem.status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="OAuth"'
    return JSONResponse({"error": problem.code}, status_code=problem.status, headers=headers)


def _params(items):
    result = {}
    for name, value in items:
        if name in result or "\0" in name or isinstance(value, str) and "\0" in value:
            raise ValueError
        result[name] = value
    return result


async def _body(request: Request, registration=False):
    media = "application/json" if registration else "application/x-www-form-urlencoded"
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != media:
        return None
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > _MAX_BYTES:
            return None
        data.extend(part)
    try:
        text = data.decode("utf-8")
        if registration:
            params = json.loads(text, object_pairs_hook=_params)
            return params if isinstance(params, dict) else None
        return _params(parse_qsl(text, keep_blank_values=True, max_num_fields=50, errors="strict"))
    except (ValueError, RecursionError):
        return None


async def registration(request: Request, server=Gateway):
    return await _body(request, registration=True)


async def form(request: Request, server=Gateway):
    return await _body(request)


Registration = Depends(registration)
FormParams = Depends(form)


@service_router.get("/metadata")
def metadata(server=Gateway):
    return server.metadata()


@service_router.post("/register")
def register(session: SessionDep, server=Gateway, params=Registration):
    try:
        if params is None:
            raise oauth.Problem("invalid_client_metadata")
        return JSONResponse(oauth.register(session, server, params), status_code=201, headers=_NO_STORE)
    except oauth.Problem as exc:
        return _error(exc)


@service_router.get("/authorize")
def authorize(request: Request, session: SessionDep, server=Gateway):
    try:
        if len(request.scope["query_string"]) > _MAX_BYTES:
            raise ValueError
        params = _params(request.query_params.multi_items())
        location = oauth.authorize(session, server, params)
        return RedirectResponse(location, status_code=302, headers=_NO_STORE)
    except ValueError:
        return _error(oauth.Problem("invalid_request"))
    except oauth.Problem as exc:
        return _error(exc)


@service_router.post("/token")
def token(request: Request, session: SessionDep, server=Gateway, params=FormParams):
    try:
        if params is None or len(request.headers.getlist("authorization")) > 1:
            raise oauth.Problem("invalid_request")
        return JSONResponse(oauth.token(session, server, params, request.headers.get("authorization")), headers=_NO_STORE)
    except oauth.Problem as exc:
        return _error(exc)


@service_router.post("/revoke")
def revoke(request: Request, session: SessionDep, server=Gateway, params=FormParams):
    try:
        if params is None or len(request.headers.getlist("authorization")) > 1:
            raise oauth.Problem("invalid_request")
        oauth.revoke_token(session, server, params, request.headers.get("authorization"))
        return Response(status_code=200, headers=_NO_STORE)
    except oauth.Problem as exc:
        return _error(exc)


def _person(request: Request, response: Response, principal: Principal | None = Caller):
    if not get_settings().proposer_mcp_oauth_secret:
        raise HTTPException(404)
    if not principal or principal.via != "user" or not principal.person or not request.state.membership_id:
        raise HTTPException(403, "Sign in to manage connected apps.")
    response.headers.update(_NO_STORE)


router = APIRouter(prefix="/oauth", tags=["oauth"], dependencies=[Depends(_person)])


class ConsentRead(BaseModel):
    id: UUID
    client_name: str
    client_uri: str | None
    redirect_host: str
    workspace: str
    organization_id: UUID
    scopes: list[str]
    expires_at: datetime
    setup_requires_owner: bool = True


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow: StrictBool


class Redirect(BaseModel):
    redirect_to: str


class GrantRead(BaseModel):
    id: UUID
    client_name: str
    person: str
    person_id: UUID
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None


@router.get("/requests/{request_id}")
def pending(request_id: UUID, session: SessionDep, principal=Caller) -> ConsentRead:
    row = oauth.pending(session, request_id)
    client = session.get(OAuthClient, row.client_id)
    return ConsentRead(id=row.id, client_name=client.name, client_uri=client.uri,
                       redirect_host=urlsplit(row.redirect_uri).netloc, workspace=principal.organization_slug,
                       organization_id=principal.organization_id, scopes=row.scopes, expires_at=row.expires_at)


@router.post("/requests/{request_id}/decision")
def decide(request: Request, request_id: UUID, session: SessionDep, decision: Decision, principal=Caller) -> Redirect:
    row = oauth.pending(session, request_id)
    target = oauth.decide(session, row, principal, request.state.membership_id, request.state.membership_role, decision.allow)
    return Redirect(redirect_to=target)


@router.get("/grants")
def grants(request: Request, session: SessionDep, principal=Caller) -> list[GrantRead]:
    owner = principal.role == request.state.membership_role == "owner"
    rows = oauth.list_grants(session, principal.organization_id, principal.person.person_id, owner)
    return [GrantRead(id=row.id, person=row.person_name, person_id=row.person_id, client_name=name,
                      scopes=row.scopes, created_at=row.created_at, last_used_at=row.last_used_at) for row, name in rows]


@router.delete("/grants/{grant_id}", status_code=204)
def disconnect(grant_id: UUID, request: Request, session: SessionDep, principal=Caller):
    owner = principal.role == request.state.membership_role == "owner"
    oauth.revoke_grant(session, principal.organization_id, principal.person.person_id, owner, grant_id)
    return Response(status_code=204, headers=_NO_STORE)
