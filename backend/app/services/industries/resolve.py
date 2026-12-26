"""Which kind of work a proposal has. "None" means no questions and no note, as before there were any."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import UUID

from sqlmodel import Session, select

from app.core import auth
from app.core.tenancy import campaign_for_proposal
from app.models import AgentRun, Campaign, Proposal
from app.schemas.org_settings import OrgSettings
from app.services import offerings
from app.services.commercial import is_marketplace
from app.services.industries.content import CONTENT, INDUSTRIES, Industry
from app.services.planning_documents.templates import READY_MADE
from app.services.settings_store import get_org_settings

CHOOSE_A_SERVICE = "Choose a service, so we know what kind of work this is."
SERVICE_DOES_NOT_SAY = "This service does not say what kind of work it is. You can set that on the service."


@dataclass(frozen=True)
class KindOfWork:
    industry: Industry | None = None
    message: str | None = None  # why there is none, when the person can do something about it

    @property
    def name(self) -> str | None:
        return READY_MADE[self.industry.key].name if self.industry else None


def base_of(settings: OrgSettings, key: str) -> str | None:
    """The ready-made template behind a key: itself, or the one a workspace's own copy was made from."""
    own = {item.key: item.based_on for item in settings.planning_templates.templates}
    seen: set[str] = set()
    while key in own and key not in seen:
        seen.add(key)
        key = own[key] or ""
    return key if key in READY_MADE else None


def industry_of(settings: OrgSettings, key: str) -> Industry | None:
    return INDUSTRIES.get(base_of(settings, key) or "")


def _does_other_work(session: Session, organization_id: UUID | None, settings: OrgSettings, key: str) -> bool:
    """Whether an active service of the workspace is of another kind of work than its default template."""
    services = session.exec(select(Campaign).where(
        Campaign.organization_id == organization_id, Campaign.kind == offerings.OFFERING_KIND,
        Campaign.is_active.is_(True))).all()
    plans = [offerings.offering_profile(service).planning for service in services]
    return any(plan.enabled and base_of(settings, plan.document_profile) != key for plan in plans)


def _none_fits(session: Session, proposal: Proposal) -> bool:
    """Whether the job was read (services.proposal_intake) and none of the workspace's services fits it: then its usual
    kind of work is not this one's, and its questions are about something else."""
    made = session.exec(select(AgentRun.output_json).where(AgentRun.proposal_id == proposal.id, AgentRun.agent_name == "proposal_intake")).first()
    if made is None or not json.loads(made or "{}").get("read"):
        return False
    return session.exec(select(Campaign.id).where(Campaign.organization_id == proposal.organization_id, Campaign.kind == offerings.OFFERING_KIND,
                                                  Campaign.is_active.is_(True)).limit(1)).first() is not None


def kind_of_work(session: Session, proposal: Proposal) -> KindOfWork:
    """The first rule that fits decides. A workspace's default alone is not proof: a firm that does two kinds of work
    would get the wrong questions on half its proposals."""
    if (auth.is_internal(proposal.organization_id) or is_marketplace(proposal)
            or proposal.created_at.date() < CONTENT.applies_from):
        return KindOfWork()
    settings = get_org_settings(session, proposal)
    industry = industry_of(settings, proposal.document_profile)
    if industry is None:
        return KindOfWork()
    service = campaign_for_proposal(session, proposal, proposal.offering_id)
    if (proposal.document_profile != settings.document_defaults.document_profile
            or (service is not None and offerings.offering_profile(service).planning.enabled)):
        return KindOfWork(industry)
    if service is None and _none_fits(session, proposal):
        return KindOfWork(message=CHOOSE_A_SERVICE)
    if _does_other_work(session, proposal.organization_id, settings, industry.key):
        return KindOfWork(message=CHOOSE_A_SERVICE if service is None else SERVICE_DOES_NOT_SAY)
    return KindOfWork(industry)
