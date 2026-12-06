"""A machine key (alembic 0020): `prop_` and 40 base64url characters, shown once and kept as a hash.

The key itself is never stored: ``key_prefix`` (its first 20 characters) finds the row and ``secret_hash`` (SHA-256
hex of the whole key) proves it. A key belongs to one organization of the shared ``core`` schema and carries its own
role. ``organization_id`` has no foreign key: the unit suite and a host dev server have no ``core``; northstar-auth
checks on every request that the organization still exists.
"""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel

# A key is for a machine: there are no owner keys.
API_CREDENTIAL_ROLES = ("member", "viewer")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ApiCredential(SQLModel, table=True):
    __tablename__ = "api_credential"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID = Field(index=True)
    membership_id: UUID | None = Field(default=None, index=True)
    # The membership that created the key (alembic 0032): it owns the proposals an organization key creates.
    created_by_membership_id: UUID | None = Field(default=None)
    name: str
    key_prefix: str = Field(unique=True)
    secret_hash: str
    role: str  # member | viewer
    created_at: datetime = Field(default_factory=_now)
    last_used_at: datetime | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
