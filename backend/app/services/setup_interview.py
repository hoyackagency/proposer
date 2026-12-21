"""Workspace completion and short questions. The same review and apply path serves all channels."""
from pydantic import BaseModel, Field
from sqlmodel import select

from app.models import Campaign, ContractTemplate
from app.services.settings_store import NEUTRAL_SETTINGS, get_org_settings
from app.services.setup_fill import jobs
from app.services.setup_fill.sections import SECTIONS

QUESTIONS = {
    "account": ("About you", "Who signs proposals, and what email should clients use?", "Sam Lee, sam@example.com"),
    "business": ("Business", "What names do you use on proposals and on legal documents?",
                 "Pinemill Studio, registered as Pinemill Studio LLC."),
    "services": ("Services", "What do you offer and what hourly rate do you normally charge?",
                 "Website reviews at $150 per hour."),
    "experience": ("Past work", "What is one project you completed, for whom and with what result?",
                   "We simplified a retailer’s checkout and reduced abandoned orders."),
    "facts": ("Rules and facts", "What should we always remember when writing a proposal?",
              "Use short sentences and include our weekday support hours."),
    "contracts": ("Contracts", "What contract details should we use from your approved agreement?",
                  "The initial term is 12 months."),
    "proposal": ("Proposal defaults", "What style should your proposals use?", "Simple covers in warm colors."),
}


class Step(BaseModel):
    id: str
    title: str
    complete: bool
    missing: list[str]
    note: str | None = None


class SetupStatus(BaseModel):
    steps: list[Step]
    next: str | None
    complete: bool


class Question(BaseModel):
    complete: bool
    section: str | None = None
    question: str | None = None
    example: str | None = None


class Answer(BaseModel):
    section: str = Field(max_length=30)
    text: str = Field(min_length=1, max_length=300_000)


def status(session, organization_id):
    current = get_org_settings(session, organization_id)
    identity, neutral = current.identity, NEUTRAL_SETTINGS
    signer = identity.signature
    services = session.exec(select(Campaign.id).where(Campaign.organization_id == organization_id,
                            Campaign.kind == "offering", Campaign.is_active.is_(True)).limit(1)).first()
    contracts = session.exec(select(ContractTemplate.id).where(ContractTemplate.organization_id == organization_id,
                             ContractTemplate.archived_at.is_(None)).limit(1)).first()
    required = {
        "account": {"Signer name": signer and signer.name.strip(), "Signer email": signer and signer.email},
        "business": {"Business name": identity.prepared_by.strip() and identity.prepared_by != neutral.identity.prepared_by,
                     "Legal name": identity.legal_name.strip() and identity.legal_name != neutral.identity.legal_name},
        "services": {"Hourly rate": current.commercial.default_billing_rate, "An offering": services},
        "experience": {"A past project": current.writer.past_performance},
        "facts": {"A writing rule or fact": current.writer.policies or current.writer.facts},
        "contracts": {"A contract or its details": contracts or current.contract.msa_field_defaults !=
                      neutral.contract.msa_field_defaults},
        "proposal": {},
    }
    steps = []
    for key, values in required.items():
        missing = [label for label, value in values.items() if not value]
        note = None
        if (key == "proposal" and current.document_defaults == neutral.document_defaults
                and current.visuals.style_prompt == neutral.visuals.style_prompt):
            note = "Using recommended defaults."
        steps.append(Step(id=key, title=QUESTIONS[key][0], complete=not missing, missing=missing, note=note))
    pending = next((step.id for step in steps if not step.complete), None)
    return SetupStatus(steps=steps, next=pending, complete=pending is None)


def next_question(progress):
    if progress.complete:
        return Question(complete=True)
    _, question, example = QUESTIONS[progress.next]
    return Question(complete=False, section=progress.next, question=question, example=example)


def answer(session, principal, section, text):
    from fastapi import HTTPException

    if section not in QUESTIONS:
        raise HTTPException(422, "Choose a workspace setup step.")
    scope = [s.id for s in SECTIONS.values() if s.step == section and s.id != "proposal.brief"]
    return jobs.start(session, principal, session.info.get("membership_id"), text=text, scope=scope)
