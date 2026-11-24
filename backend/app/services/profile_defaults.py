"""Leaf module: the built-in profile values. Imports only schemas, so settings_store and company_profile can both use it."""

from app.schemas.company_profile import CompanyProfile, ExperienceEntry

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
# A client or partner organization with no settings row starts from these, not from the Hoyack values.
NEUTRAL_PROFILE = CompanyProfile(prepared_by="Proposal team", default_support_annual_percent=None, rate_floor=0)
