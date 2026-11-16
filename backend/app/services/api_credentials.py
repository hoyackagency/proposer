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
from sqlmodel import Session, select

from app.core import db
from app.models.api_credential import API_CREDENTIAL_ROLES, ApiCredential

KEY_PREFIX = "prop_"
LOOKUP_LENGTH = 20  # how much of a key, from its start, is stored in the clear to find its row by
_RANDOM_BYTES = 30  # 40 characters of base64url


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create(session: Session, organization_id: UUID, name: str, role: str = "member",
           expires_at: datetime | None = None) -> tuple[ApiCredential, str]:
    """A new key for the organization, and the key itself, which is not kept. The caller commits."""
    name = name.strip()
    if not name:
        raise ValueError("A key needs a name")
    if role not in API_CREDENTIAL_ROLES:
        raise ValueError(f"A key's role is one of {', '.join(API_CREDENTIAL_ROLES)}, not {role!r}")
    key = KEY_PREFIX + secrets.token_urlsafe(_RANDOM_BYTES)
    credential = ApiCredential(organization_id=organization_id, name=name, key_prefix=key[:LOOKUP_LENGTH],
                               secret_hash=_digest(key), role=role, expires_at=expires_at)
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


def resolve_key(key: str) -> ResolvedKey | None:
    """What northstar-auth asks about a bearer that starts with `prop_`: the key's organization and role, or None
    when it is unknown, revoked or expired. A key that is accepted has last_used_at set to now."""
    with Session(db.engine) as session:
        credential = session.exec(
            select(ApiCredential).where(ApiCredential.key_prefix == key[:LOOKUP_LENGTH],
                                        ApiCredential.revoked_at.is_(None))  # type: ignore[union-attr]
        ).first()
        if credential is None or not hmac.compare_digest(_digest(key), credential.secret_hash):
            return None
        now = _now()
        if credential.expires_at is not None and credential.expires_at <= now:
            return None
        resolved = ResolvedKey(organization_id=credential.organization_id, role=credential.role)
        credential.last_used_at = now
        session.add(credential)
        session.commit()
    return resolved
