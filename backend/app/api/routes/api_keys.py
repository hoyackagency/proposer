"""The workspace's MCP keys, managed by its owner (phase 3, plan 09: D-04, BILL-12; T-03-31, T-03-32).

    GET    /api-keys            list the workspace's keys: name, prefix, role and dates, never the key
    POST   /api-keys            make a key; the key itself is in this response and nowhere afterwards
    DELETE /api-keys/{key_id}   revoke a key (it stays listed, with the time)

All three are for an owner signed in to the app. A member or viewer gets 403 ``insufficient_role``; a key gets 403
``machine_key_read_only`` (a key cannot make or revoke keys). Making a key also needs the plan's MCP access
(``mcp_access``, in both Sales Rep and Founder Edition since spine 0031, OD-2): 403 ``feature_not_in_plan`` with no plan
or trial in force, 402 ``payment_required`` after a failed payment. Listing and revoking stay open whatever the plan,
so an owner whose plan lapsed can still see and stop the keys they made.

A key made here is an organization (machine) key: it has no ``membership_id`` and the owner is recorded as its
creator (``created_by``), which is who owns the proposals it makes. A key with a ``membership_id`` resolves to a person
and Proposer then treats it as private-only (the Updraft keys of ``scripts/api_key.py``), so the MCP write routes would
refuse it. Those person keys are not listed or revoked here. A key's role is ``member`` (the default) or ``viewer``,
never above member (``api_credentials.create``).

The key value is shown once, in the create response, with ``Cache-Control: no-store``; the database keeps a hash and
nothing here logs it.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from northstar_auth import Principal
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select

from app.api.deps import SessionDep
from app.core import plan_features
from app.core.auth import Owner
from app.models.api_credential import ApiCredential
from app.services import api_credentials

router = APIRouter(tags=["api keys"])


class ApiKeyRead(BaseModel):
    """A key as it is listed: no value, no digest."""

    id: UUID
    name: str
    key_prefix: str
    role: str
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None


class ApiKeyCreated(ApiKeyRead):
    key: str = Field(description="The key itself. Shown only in this response; copy it now.")


class ApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    role: Literal["member", "viewer"] = "member"


def _organization(principal: Principal | None):
    if principal is None:  # sign-in is off: there is no workspace to hold keys
        raise HTTPException(status_code=409, detail="Workspace keys need sign-in, which is off on this installation.")
    return principal.organization_id


def _read(credential: ApiCredential) -> dict:
    return ApiKeyRead.model_validate(credential, from_attributes=True).model_dump()


def _own(session, organization_id, key_id: UUID) -> ApiCredential:
    """The workspace's organization key, or a 404: another workspace's key and a person's key look like none."""
    credential = session.get(ApiCredential, key_id)
    if credential is None or credential.organization_id != organization_id or credential.membership_id is not None:
        raise HTTPException(status_code=404, detail="Key not found")
    return credential


@router.get("/api-keys", operation_id="listApiKeys", response_model=list[ApiKeyRead])
def list_api_keys(session: SessionDep, principal: Principal | None = Owner) -> list[dict]:
    """The workspace's organization keys, newest first, revoked ones included. Never the key or its digest."""
    organization_id = _organization(principal)
    rows = session.exec(select(ApiCredential).where(
        ApiCredential.organization_id == organization_id, ApiCredential.membership_id.is_(None))  # type: ignore[union-attr]
        .order_by(ApiCredential.created_at.desc())).all()
    return [_read(row) for row in rows]


@router.post("/api-keys", operation_id="createApiKey", response_model=ApiKeyCreated, status_code=201)
def create_api_key(body: ApiKeyCreate, request: Request, response: Response, session: SessionDep,
                   principal: Principal | None = Owner) -> dict:
    """Make a key for the workspace. Needs the plan's MCP access. The value is in this response only."""
    organization_id = _organization(principal)
    try:
        plan_features.require(organization_id, plan_features.MCP)
    except plan_features.FeatureNotInPlan as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc
    # The owner is the creator and nothing more: membership_id would make a person's key (private-only), which the MCP
    # write routes refuse. require_caller left the owner's membership on the request.
    credential, key = api_credentials.create(
        session, organization_id, body.name, body.role,
        created_by=getattr(request.state, "membership_id", None))
    session.commit()
    session.refresh(credential)
    response.headers["Cache-Control"] = "no-store"
    return {**_read(credential), "key": key}


@router.delete("/api-keys/{key_id}", operation_id="revokeApiKey", response_model=ApiKeyRead)
def revoke_api_key(key_id: UUID, session: SessionDep, principal: Principal | None = Owner) -> dict:
    """Stop a key working, from now. It stays listed with the time; revoking it again keeps the first time."""
    organization_id = _organization(principal)
    credential = _own(session, organization_id, key_id)
    api_credentials.revoke(session, credential.id)
    session.commit()
    session.refresh(credential)
    return _read(credential)
