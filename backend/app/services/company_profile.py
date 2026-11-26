"""The company profile: policies, past performance library and defaults, as a view over the settings store.

The profile is an organization's settings document (app.services.settings_store) in the shape CompanyProfile has
always had. Reading it never writes; saving it writes every group as one version by the system.
"""

from uuid import UUID

from sqlalchemy import inspect
from sqlmodel import Session

from app.core import auth
from app.core.tenancy import organization_of
from app.models import Proposal
from app.schemas.company_profile import CompanyProfile, ExperienceEntry  # noqa: F401
from app.schemas.org_settings import to_profile
from app.services.profile_defaults import DEFAULT_PROFILE, NEUTRAL_PROFILE, UPWORK_PAYMENT_POLICY  # noqa: F401  (re-exported)
from app.services.settings_store import DEFAULT_SETTINGS, NEUTRAL_SETTINGS, SYSTEM, get_org_settings, write_profile

AGENT_KEY = "company_profile"  # the agent-config key the profile was stored under; /agent-configs refuses it


def get_profile(session: Session, organization_id: UUID | None = None) -> CompanyProfile:
    """The organization's profile; None means the session's organization, then the null row. It never writes."""
    return to_profile(get_org_settings(session, organization_id))


def prepared_by(source: Proposal | Session | None) -> str:
    """The "Prepared by" name for a proposal (its organization's) or a session (the session's organization).

    A row in no session, or None, has no store to read: no organization reads the defaults, an internal organization
    the defaults too, and any other organization the neutral defaults.
    """
    if isinstance(source, Session):
        return get_profile(source).prepared_by
    session = getattr(inspect(source, raiseerr=False), "session", None) if source is not None else None
    organization_id = getattr(source, "organization_id", None)
    if session is not None:
        return get_profile(session, organization_id).prepared_by
    if organization_id is None or auth.organization_kind(organization_id) == "internal":
        return DEFAULT_SETTINGS.identity.prepared_by
    return NEUTRAL_SETTINGS.identity.prepared_by


def save_profile(session: Session, profile: CompanyProfile, *, organization_id: UUID | None = None) -> CompanyProfile:
    """Writes the profile to the organization's settings (None: the session's), recorded as the system. For seeders,
    scripts and tests; it commits."""
    write_profile(session, organization_id if organization_id is not None else organization_of(session), profile,
                  expected_version=None, actor=SYSTEM)
    return profile
