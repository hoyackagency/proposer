"""Short-lived credentials for the tools bridge. No configured keys means no delegation."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Literal
from uuid import UUID

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from northstar_auth import ResolvedKey
from sqlmodel import Session

from app.core import db
from app.core.config import get_settings
from app.services.api_credentials import resolve_membership

CredentialKind = Literal["person", "org_key", "membership_key", "delegated", "oauth"]
DELEGATED_PREFIX = "nsd_"


@dataclass(frozen=True)
class Claims:
    person: UUID
    organization: UUID
    membership: UUID
    turn: UUID
    scopes: tuple[str, ...]
    kind: Literal["delegated", "oauth"] = "delegated"


# NorthstarAuth invokes its resolver synchronously, supplying only the bearer. Carry the
# verified claims back to that invocation's request without caching credentials across requests.
_request = ContextVar("delegation_request", default=None)


@contextmanager
def resolving(request):
    handle = _request.set(request)
    try:
        yield
    finally:
        _request.reset(handle)


@lru_cache(maxsize=2)
def parse_verify_keys(text: str) -> dict[str, Ed25519PublicKey]:
    result = {}
    for block in text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        kid, _, pem = block.strip().partition(":")
        kid = kid.strip()
        key = serialization.load_pem_public_key(pem.strip().encode())
        if not kid or kid in result or not isinstance(key, Ed25519PublicKey):
            raise ValueError("Invalid delegation key configuration")
        result[kid] = key
    return result


def verify_delegated(token, keys, now=None) -> Claims | None:
    if len(token) > 2048 or not token.startswith(DELEGATED_PREFIX) or not keys:
        return None
    encoded = token[len(DELEGATED_PREFIX):]
    try:
        header = jwt.get_unverified_header(encoded)
        key = keys[header["kid"]]
        if not isinstance(key, Ed25519PublicKey) or header.get("crit"):
            return None
        data = jwt.decode(encoded, key, algorithms=["EdDSA"], issuer="northstar-tools-bridge",
                          audience="northstar-proposer", leeway=10, options={
                              "require": ["sub", "org", "mem", "turn", "scope", "iat", "exp", "aud", "iss"],
                              "strict_aud": True,
                          })
        current = datetime.now(UTC).timestamp() if now is None else now
        issued, expires = data["iat"], data["exp"]
        if (type(issued) is not int or type(expires) is not int or not 0 < expires - issued <= 120
                or issued > current + 10 or expires <= current - 10):
            return None
        scopes = data["scope"]
        if scopes not in (["proposals"], ["proposals", "setup"], ["setup", "proposals"]):
            return None
        ids = [data[name] for name in ("sub", "org", "mem", "turn")]
        if any(not isinstance(value, str) for value in ids):
            return None
        return Claims(*(UUID(value) for value in ids), tuple(scopes))
    except (jwt.PyJWTError, TypeError, ValueError, KeyError, OverflowError, RecursionError):
        return None


def resolve_delegated(bearer: str) -> ResolvedKey | None:
    try:
        keys = parse_verify_keys(get_settings().northstar_delegation_verify_keys)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return None
    claims = verify_delegated(bearer, keys)
    if not claims:
        return None
    with Session(db.engine) as session:
        current = resolve_membership(session, claims.organization, membership_id=claims.membership)
        if (not current or current.id != claims.membership or current.person_id != claims.person
                or current.role not in ("viewer", "member", "owner")):
            return None
        role = current.role
        if role == "owner" and "setup" not in claims.scopes:
            role = "member"
    record_claims(claims)
    return ResolvedKey(organization_id=claims.organization, person_id=claims.person, role=role)


def record_claims(claims: Claims) -> None:
    request = _request.get()
    if request is not None:
        request.state.delegation = claims


def classify(principal, delegation) -> CredentialKind:
    if principal.via != "api_key":
        return "person"
    if delegation is not None:
        return delegation.kind
    return "org_key" if principal.person is None else "membership_key"


def credential_details(request):
    return request.state.credential_kind, request.state.credential_scopes, request.state.membership_id
