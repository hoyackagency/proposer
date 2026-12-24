"""The company profile: policies, past performance library and defaults, as a view over the settings store.

The profile is an organization's settings document (app.services.settings_store) in the shape CompanyProfile has
always had. Reading it never writes; saving it writes every group as one version by the system.

The name documents print is not always the stored one: a workspace where nobody typed a "Prepared by" name holds the
neutral seed ("Proposal team"), and its documents print the workspace's own name (``printed_name``).
"""

import logging
from uuid import UUID

from northstar_auth import scope_to_organization
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from app.core import auth, db
from app.core.tenancy import organization_of
from app.models import Proposal
from app.schemas.company_profile import CompanyProfile, ExperienceEntry  # noqa: F401
from app.schemas.org_settings import IdentitySettings, to_profile
from app.services.profile_defaults import DEFAULT_PROFILE, NEUTRAL_PROFILE, UPWORK_PAYMENT_POLICY  # noqa: F401  (re-exported)
from app.services.settings_store import (
    DEFAULT_SETTINGS, NEUTRAL_SETTINGS, SYSTEM, get_org_settings, organization_for, write_profile,
)

LOGGER = logging.getLogger(__name__)

AGENT_KEY = "company_profile"  # the agent-config key the profile was stored under; /agent-configs refuses it


def get_profile(session: Session, organization_id: UUID | None = None) -> CompanyProfile:
    """The organization's profile; None means the session's organization, then the null row. It never writes."""
    return to_profile(get_org_settings(session, organization_id))


_WORKSPACE_NAME = text("select name from core.organizations where id = :organization_id")


def workspace_name(organization_id: UUID | None) -> str | None:
    """The workspace's own name in `core.organizations`, on one line; None when there is none to read: no
    organization, sign-in off, a database without `core` (SQLite), no such organization, or a failed read (logged).
    Asked on every call: a workspace can be renamed."""
    if organization_id is None or not auth.enabled() or db.engine.dialect.name != "postgresql":
        return None
    try:
        with auth._connect() as connection, connection.begin():
            scope_to_organization(connection, organization_id)
            name = connection.execute(_WORKSPACE_NAME, {"organization_id": organization_id}).scalar_one_or_none()
    except SQLAlchemyError as error:
        LOGGER.warning("company_profile.workspace_name_unread organization_id=%s error=%s", organization_id,
                       type(error).__name__)
        return None
    return " ".join((name or "").split()) or None


def printed_name(stored: str, organization_id: UUID | None) -> str:
    """The name a document prints for a stored "Prepared by": the stored one, unless it is the neutral seed nobody
    typed. That one gives way to the workspace's name, and prints only when the workspace's name cannot be read."""
    if stored != NEUTRAL_PROFILE.prepared_by:
        return stored
    return workspace_name(organization_id) or stored


def printed_identity(session: Session, organization_id: UUID | None) -> IdentitySettings:
    """The organization's identity settings (None: the session's organization's, then the null row's) with the name its
    documents print as prepared_by. Never save it."""
    organization_id = organization_for(session, organization_id)
    identity = get_org_settings(session, organization_id).identity
    return identity.model_copy(update={"prepared_by": printed_name(identity.prepared_by, organization_id)})


def prepared_by(source: Proposal | Session | None) -> str:
    """The "Prepared by" name documents print for a proposal (its organization's) or a session (the session's
    organization): see ``printed_name``. ``get_profile`` has the stored one.

    A row in no session, or None, has no store to read: no organization reads the defaults, an internal organization
    the defaults too, and any other organization the neutral defaults.
    """
    if isinstance(source, Session):
        return printed_identity(source, None).prepared_by
    session = getattr(inspect(source, raiseerr=False), "session", None) if source is not None else None
    organization_id = getattr(source, "organization_id", None)
    if session is not None:
        return printed_identity(session, organization_id).prepared_by
    if organization_id is None or auth.organization_kind(organization_id) == "internal":
        return DEFAULT_SETTINGS.identity.prepared_by
    return printed_name(NEUTRAL_SETTINGS.identity.prepared_by, organization_id)


def save_profile(session: Session, profile: CompanyProfile, *, organization_id: UUID | None = None) -> CompanyProfile:
    """Writes the profile to the organization's settings (None: the session's), recorded as the system. For seeders,
    scripts and tests; it commits."""
    write_profile(session, organization_id if organization_id is not None else organization_of(session), profile,
                  expected_version=None, actor=SYSTEM)
    return profile
