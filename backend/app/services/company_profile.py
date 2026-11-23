"""The Hoyack company profile: policies, past performance library and defaults (one AgentConfig row)."""

import json
from uuid import UUID

from sqlalchemy import inspect
from sqlmodel import Session, select

from app.core.tenancy import organization_of
from app.models import AgentConfig
from app.schemas.company_profile import CompanyProfile, ExperienceEntry  # noqa: F401
from app.services.profile_defaults import DEFAULT_PROFILE, NEUTRAL_PROFILE, UPWORK_PAYMENT_POLICY  # noqa: F401  (re-exported)

AGENT_KEY = "company_profile"


def _stored(session: Session, organization_id: UUID | None) -> AgentConfig | None:
    return session.exec(select(AgentConfig).where(
        AgentConfig.agent_key == AGENT_KEY,
        AgentConfig.organization_id == organization_id,
    )).first()


def _default(organization_id: UUID | None) -> CompanyProfile:
    if organization_id is None:
        return DEFAULT_PROFILE.model_copy(deep=True)
    return NEUTRAL_PROFILE.model_copy(deep=True)


def get_profile(session: Session, organization_id: UUID | None = None) -> CompanyProfile:
    organization_id = organization_of(session) if organization_id is None else organization_id
    row = _stored(session, organization_id)
    return CompanyProfile.model_validate_json(row.settings_json) if row else _default(organization_id)


def prepared_by(source) -> str:
    session = source if isinstance(source, Session) else getattr(inspect(source, raiseerr=False), "session", None)
    organization_id = getattr(source, "organization_id", None)
    if session is None:
        return _default(organization_id).prepared_by
    return get_profile(session, organization_id).prepared_by


def save_profile(session: Session, profile: CompanyProfile) -> CompanyProfile:
    organization_id = organization_of(session)
    row = _stored(session, organization_id)
    if row is None:
        row = AgentConfig(name="Company profile", agent_key=AGENT_KEY, organization_id=organization_id,
                          description="Policies, past performance and defaults.")
    row.settings_json = json.dumps(profile.model_dump(mode="json"), indent=2)
    session.add(row)
    session.commit()
    return profile
