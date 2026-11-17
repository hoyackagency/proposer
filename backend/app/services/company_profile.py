"""The Hoyack company profile: policies, past performance library and defaults (one AgentConfig row)."""

import json

from sqlalchemy import inspect
from sqlmodel import Session, select

from app.models import AgentConfig
from app.schemas.company_profile import CompanyProfile, ExperienceEntry

AGENT_KEY = "company_profile"
# Alembic 0008 rewrites the previous sentence in stored profiles to this one; keep the two in step.
UPWORK_PAYMENT_POLICY = (
    "When the proposal is Upwork-safe, all payments run through Upwork: time-and-materials work is billed weekly through an "
    "Upwork hourly contract with no advance and no escrow, and fixed-price work is funded per milestone in Upwork milestone "
    "escrow; never ask for payment outside Upwork."
)
DEFAULT_PROFILE = CompanyProfile(
    policies=[
        "Never offer, promise or describe a warranty or warranty period; Hoyack provides no warranty.",
        "Ongoing support is offered only through the support setting; do not invent other support or maintenance terms.",
        UPWORK_PAYMENT_POLICY,
        "Do not name team members other than Brandon Cross; their names are disclosed after the MSA is executed.",
        "Never mention margins, cost rates, utilization, platform fees, financing, rate floors or internal pricing mechanics.",
    ],
    past_performance=[
        ExperienceEntry(
            id="fintech-platform", title="Fintech platform build", client_type="a fintech company",
            summary="Led a multi-million-dollar fintech build that raised $50 million and has moved several billion dollars across its rails.",
            tags=["fintech", "payments", "platform", "integration"],
        ),
        ExperienceEntry(
            id="pharma-dea-automation", title="Controlled-substance automation", client_type="a large pharmaceutical company",
            summary="Built automation that moves DEA controlled-substance transactions between providers and pharmacies through API interfaces wrapped around applications that had no APIs of their own.",
            tags=["healthcare", "compliance", "rpa", "integration", "api"],
        ),
        ExperienceEntry(
            id="sage-expertise", title="Sage expertise", client_type="Sage customers",
            summary="Has worked with Sage since the 1990s, built a perception-loop skill for operating Sage, and is a partner in a Sage reseller.",
            tags=["sage", "accounting", "erp", "integration"],
        ),
        ExperienceEntry(
            id="local-service-automation", title="Local service automation", client_type="small local service companies",
            summary="Delivered automation for small local service companies.",
            tags=["field-service", "smb", "automation"],
        ),
    ],
)


def _stored(session: Session) -> AgentConfig | None:
    return session.exec(select(AgentConfig).where(AgentConfig.agent_key == AGENT_KEY)).first()


def get_profile(session: Session) -> CompanyProfile:
    row = _stored(session)
    if row is None:
        return save_profile(session, DEFAULT_PROFILE)
    return CompanyProfile.model_validate_json(row.settings_json)


def prepared_by(source) -> str:
    """The name printed as "Prepared by" on every cover and as the version history's Author: the profile's, the one place it
    is stated (owner 2026-11-17). `source` is a session, or a stored row of the export (its proposal) whose session is used.
    A render never writes, so a missing profile is not seeded here: it, a row in no session and None read the default."""
    session = source if isinstance(source, Session) else getattr(inspect(source, raiseerr=False), "session", None)
    row = _stored(session) if session is not None else None
    return (CompanyProfile.model_validate_json(row.settings_json) if row is not None else DEFAULT_PROFILE).prepared_by


def save_profile(session: Session, profile: CompanyProfile) -> CompanyProfile:
    row = _stored(session)
    if row is None:
        row = AgentConfig(name="Hoyack company profile", agent_key=AGENT_KEY, description="Policies, past performance and defaults.")
    row.settings_json = json.dumps(profile.model_dump(mode="json"), indent=2)
    session.add(row)
    session.commit()
    return profile

