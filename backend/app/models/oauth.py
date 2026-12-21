"""OAuth server records. Secrets, codes and bearer tokens are stored as digests only."""
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import JSON, DateTime, UniqueConstraint
from sqlmodel import Field, SQLModel


def now():
    return datetime.now(UTC)


def timestamp(**kwargs):
    return Field(sa_type=DateTime(timezone=True), **kwargs)


class OAuthClient(SQLModel, table=True):
    __tablename__ = "oauth_client"
    client_id: str = Field(primary_key=True)
    issuer: str
    kind: str = "dcr"
    name: str
    uri: str | None = None
    redirect_uris: list[str] = Field(sa_type=JSON)
    token_endpoint_auth_method: str
    client_secret_hash: str | None = None
    grant_types: list[str] = Field(sa_type=JSON)
    jwks_uri: str | None = None
    cached_metadata: dict | None = Field(default=None, sa_type=JSON)
    fetched_at: datetime | None = timestamp(default=None)
    created_at: datetime = timestamp(default_factory=now)
    last_used_at: datetime | None = timestamp(default=None)


class OAuthAuthorizationRequest(SQLModel, table=True):
    __tablename__ = "oauth_authorization_request"
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    client_id: str = Field(foreign_key="oauth_client.client_id", ondelete="CASCADE")
    redirect_uri: str
    state: str | None = None
    code_challenge: str
    scopes: list[str] = Field(sa_type=JSON)
    resource: str
    issuer: str
    expires_at: datetime = timestamp()
    decided_at: datetime | None = timestamp(default=None)


class OAuthGrant(SQLModel, table=True):
    __tablename__ = "oauth_grant"
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    client_id: str = Field(foreign_key="oauth_client.client_id", index=True, ondelete="CASCADE")
    organization_id: UUID = Field(index=True)
    membership_id: UUID
    person_id: UUID
    person_name: str
    scopes: list[str] = Field(sa_type=JSON)
    resource: str
    created_at: datetime = timestamp(default_factory=now)
    last_used_at: datetime | None = timestamp(default=None)
    revoked_at: datetime | None = timestamp(default=None)


class OAuthCode(SQLModel, table=True):
    __tablename__ = "oauth_code"
    code_hash: str = Field(primary_key=True)
    organization_id: UUID
    grant_id: UUID = Field(foreign_key="oauth_grant.id", ondelete="CASCADE")
    request_id: UUID = Field(foreign_key="oauth_authorization_request.id", ondelete="CASCADE", unique=True)
    redirect_uri: str
    code_challenge: str
    expires_at: datetime = timestamp()
    used_at: datetime | None = timestamp(default=None)


class OAuthToken(SQLModel, table=True):
    __tablename__ = "oauth_token"
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID
    grant_id: UUID = Field(foreign_key="oauth_grant.id", index=True, ondelete="CASCADE")
    kind: str
    lookup_prefix: str = Field(index=True)
    secret_hash: str = Field(unique=True)
    expires_at: datetime = timestamp()
    revoked_at: datetime | None = timestamp(default=None)
    replaced_by: UUID | None = None


class OAuthAssertionJti(SQLModel, table=True):
    __tablename__ = "oauth_assertion_jti"
    __table_args__ = (UniqueConstraint("client_id", "jti_hash"),)
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    client_id: str = Field(foreign_key="oauth_client.client_id", ondelete="CASCADE")
    jti_hash: str
    expires_at: datetime = timestamp()
