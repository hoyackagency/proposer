"""Machine keys: `prop_` and 40 base64url characters, shown once and kept as a hash (NRST-26).

A key belongs to one organization and carries its own role (member or viewer). It acts as a machine, for no person.
Keys are made and revoked with ``python -m scripts.api_key`` in backend/; there is no screen for them yet.
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timezone
from uuid import UUID

from northstar_auth import ResolvedKey
from sqlalchemy import text
from sqlmodel import Session, select

from app.core import db
from app.services import owners
from app.models.api_credential import API_CREDENTIAL_ROLES, ApiCredential

KEY_PREFIX = "prop_"
LOOKUP_LENGTH = 20  # how much of a key, from its start, is stored in the clear to find its row by
_RANDOM_BYTES = 30  # 40 characters of base64url


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def resolve_membership(session: Session, organization_id: UUID, *,
                       person_id: UUID | None = None, membership_id: UUID | None = None):
    return session.execute(
        text("SELECT * FROM core.active_membership(:org, :person, :membership)"),
        {"org": organization_id, "person": person_id, "membership": membership_id},
    ).one_or_none()


def create(session: Session, organization_id: UUID, name: str, role: str = "member",
           expires_at: datetime | None = None, *, membership_id: UUID | None = None,
           created_by: UUID | None = None) -> tuple[ApiCredential, str]:
    """A new key for the organization, and the key itself, which is not kept. The caller commits."""
    name = name.strip()
    if not name:
        raise ValueError("A key needs a name")
    if role not in API_CREDENTIAL_ROLES:
        raise ValueError(f"A key's role is one of {', '.join(API_CREDENTIAL_ROLES)}, not {role!r}")
    if membership_id is not None and not resolve_membership(session, organization_id, membership_id=membership_id):
        raise ValueError("Membership is unavailable in the selected organization")
    if created_by is not None and not resolve_membership(session, organization_id, membership_id=created_by):
        raise ValueError("The creating membership is unavailable in the selected organization")
    key = KEY_PREFIX + secrets.token_urlsafe(_RANDOM_BYTES)
    credential = ApiCredential(organization_id=organization_id, name=name, key_prefix=key[:LOOKUP_LENGTH],
                               secret_hash=_digest(key), role=role, expires_at=expires_at, membership_id=membership_id,
                               created_by_membership_id=created_by or membership_id
                               or owners.organization_owner(session, organization_id))
    session.add(credential)
    session.flush()
    return credential, key


def revoke(session: Session, credential_id: UUID) -> ApiCredential | None:
    """Stop a key working, from now; it stays listed. A key already revoked keeps its first time. None: no such key."""
    credential = session.get(ApiCredential, credential_id)
    if credential is not None and credential.revoked_at is None:
        credential.revoked_at = _now()
        session.add(credential)
        session.flush()
    return credential


def _valid_key(session: Session, key: str, now: datetime) -> ApiCredential | None:
    credential = session.exec(
        select(ApiCredential).where(ApiCredential.key_prefix == key[:LOOKUP_LENGTH],
                                    ApiCredential.revoked_at.is_(None))  # type: ignore[union-attr]
    ).first()
    if credential is None or not hmac.compare_digest(_digest(key), credential.secret_hash):
        return None
    if credential.expires_at is not None and credential.expires_at <= now:
        return None
    return credential


def creator_of(session: Session, key: str) -> UUID | None:
    """Who owns what an organization key creates: the membership that created the key while it is still an active
    membership of the key's organization, else the organization's owner (a creator who left owns nothing new)."""
    credential = _valid_key(session, key, _now())
    if credential is None:
        return None
    creator = credential.created_by_membership_id
    if creator is not None and owners.membership_active(session, credential.organization_id, creator):
        return creator
    return owners.organization_owner(session, credential.organization_id)


def bound_membership(session: Session, key: str, org: UUID, person: UUID):
    credential = _valid_key(session, key, _now())
    if credential is None or credential.organization_id != org or credential.membership_id is None:
        return None
    return resolve_membership(session, org, person_id=person, membership_id=credential.membership_id)


def resolve_key(key: str) -> ResolvedKey | None:
    """Resolve an active key and update its last-used time."""
    with Session(db.engine) as session:
        now = _now()
        credential = _valid_key(session, key, now)
        if credential is None:
            return None
        person_id, role = None, credential.role
        if credential.membership_id is not None:
            current = resolve_membership(session, credential.organization_id, membership_id=credential.membership_id)
            if current is None:
                return None
            person_id = current.person_id
            if current.role == "viewer":
                role = "viewer"
        resolved = ResolvedKey(organization_id=credential.organization_id, role=role, person_id=person_id)
        credential.last_used_at = now
        session.add(credential)
        session.commit()
    return resolved
