"""The Hoyack company profile: policies, past performance library and defaults (one AgentConfig row)."""

import json
import logging

from sqlmodel import Session, select

from app.models import AgentConfig
from app.schemas.company_profile import CompanyProfile, ExperienceEntry

AGENT_KEY = "company_profile"
DEFAULT_PROFILE = CompanyProfile(
    policies=[
        "Never offer, promise or describe a warranty or warranty period; Hoyack provides no warranty.",
        "Ongoing support is offered only through the support setting; do not invent other support or maintenance terms.",
        "When the proposal is Upwork-safe, all payments run through Upwork milestone escrow; never ask for payment outside Upwork.",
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


def get_profile(session: Session) -> CompanyProfile:
    row = session.exec(select(AgentConfig).where(AgentConfig.agent_key == AGENT_KEY)).first()
    if row is None:
        return save_profile(session, DEFAULT_PROFILE)
    return CompanyProfile.model_validate_json(row.settings_json)


def save_profile(session: Session, profile: CompanyProfile) -> CompanyProfile:
    row = session.exec(select(AgentConfig).where(AgentConfig.agent_key == AGENT_KEY)).first()
    if row is None:
        row = AgentConfig(name="Hoyack company profile", agent_key=AGENT_KEY, description="Policies, past performance and defaults.")
    row.settings_json = json.dumps(profile.model_dump(mode="json"), indent=2)
    session.add(row)
    session.commit()
    return profile


def _session() -> Session:
    from app.core.db import engine

    return Session(engine)


def load() -> CompanyProfile:
    """The stored profile, or DEFAULT_PROFILE when the database is unavailable."""
    try:
        with _session() as session:
            row = session.exec(select(AgentConfig).where(AgentConfig.agent_key == AGENT_KEY)).first()
            return CompanyProfile.model_validate_json(row.settings_json) if row else DEFAULT_PROFILE
    except Exception:
        logging.getLogger("app.company_profile").warning("company profile unavailable; using the default", exc_info=True)
        return DEFAULT_PROFILE
