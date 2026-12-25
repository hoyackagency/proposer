"""The seed of the organization settings: the values a settings document starts from (Unified Settings step 5).

These are the only home of the commercial, internal pricing, identity, contract and document defaults, and of the
Hoyack identity literals (name, address, signature, website); the groups in app.schemas.org_settings have
no Python defaults of their own. Each value is the literal the code used before it became a setting. The weekly pace
and the short-bid cutoff are the one exception: they are read from the organization's active `proposal_writer` agent
config when it holds a usable value there (the compatibility read). Alembic 0027 keeps a frozen copy of these values
and of that rule.
"""

import math
from uuid import UUID

from sqlmodel import Session

from app.schemas.company_profile import CompanyProfile, ExperienceEntry
from app.schemas.org_settings import (
    BrandColors, CommercialSettings, ContractSettings, DocumentDefaults, FixedPriceTerms, HourlyTerms, IdentitySettings,
    InternalPricingSettings, MethodPaymentTerms, MsaFieldSettings, OrgSettings, PhoneLine, SignatureBlock,
    SubscriptionTerms, VisualsSettings, from_profile,
)
from app.schemas.quote import QuoteTerms
from app.services import design_tokens
from app.services.visuals import prompts

# Defined before the profiles below: CompanyProfile's prepared_by default reads it.
SEED_PREPARED_BY = "Brandon Cross"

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

HOYACK_SIGNATURE = SignatureBlock(
    name=SEED_PREPARED_BY, title="CEO, Hoyack LLC", email="brandon@hoyack.com",
    phones=[PhoneLine(number="(210)639-8324", label="Cell"), PhoneLine(number="(512) 967-3270", label="Office")],
    scheduling_url="https://calendly.com/hoyack",
)
# Every way the Hoyack address was written in drafts before it became a setting, in the order the scrubber tries them.
LEGACY_ADDRESS_VARIANTS: tuple[str, ...] = (
    "118 Broadway, \\#221, San Antonio, TX 78205",
    "118 Broadway, #221, San Antonio, TX 78205",
    "118 Broadway, #221, San Antonio TX 78205",
    "118 Broadway, Suite 221, San Antonio, Texas 78205",
    "118 Broadway, Suite 221 San Antonio, Texas 78205",
    "118 Broadway",
    "Suite 221",
    "San Antonio, Texas 78205",
    "San Antonio TX 78205",
    "San Antonio, TX 78205",
)
SEED_MSA_TEMPLATE = "MSA-2026.md"
NO_MSA = "none"

WRITER_AGENT_KEY = "proposal_writer"
SEED_HOURLY_TERMS = HourlyTerms(advance_percent=20, net_days=None)
SEED_BILLING_RATE = 125
SEED_SUPPORT_ANNUAL_PERCENT = 15.0
SEED_WEEKLY_PACE_HOURS = 15
SEED_MAX_PACE_HOURS = 40
SEED_SHORT_BID_BUDGET_MAX = 10000


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _writer_settings(session: Session | None, organization_id: UUID | None) -> dict:
    if session is None:
        return {}
    # Imported here: the writer imports the company profile, which imports the settings store, which imports this.
    from app.services.proposal_writer_service import _active_agent_settings

    return _active_agent_settings(session, WRITER_AGENT_KEY, organization_id)


def seed_commercial(session: Session | None, organization_id: UUID | None = None) -> CommercialSettings:
    """The commercial group's starting values. With a session, the weekly pace and the short-bid cutoff come from
    the organization's (None: the session's) active proposal_writer config when they are usable numbers there: a
    pace above 0 and at most the maximum pace, a cutoff of 0 or more. With None, no agent config is read."""
    writer = _writer_settings(session, organization_id)
    pace = _number(writer.get("default_weekly_hours"))
    cutoff = _number(writer.get("short_bid_budget_max"))
    return CommercialSettings(
        default_billing_rate=SEED_BILLING_RATE,
        default_support_annual_percent=SEED_SUPPORT_ANNUAL_PERCENT,
        payment_terms=MethodPaymentTerms(
            hourly=SEED_HOURLY_TERMS.model_copy(),
            fixed_price=FixedPriceTerms(deposit_percent=20, net_days=30),
            subscription=SubscriptionTerms(net_days=15),
        ),
        weekly_pace_hours=pace if pace is not None and 0 < pace <= SEED_MAX_PACE_HOURS else SEED_WEEKLY_PACE_HOURS,
        max_pace_hours=SEED_MAX_PACE_HOURS,
        short_bid_budget_max=cutoff if cutoff is not None and cutoff >= 0 else SEED_SHORT_BID_BUDGET_MAX,
        quote_defaults=QuoteTerms(term_months=12, renewal="renew", deposit_basis="labor_only"),
        validity_days=None,
    )


def seed_internal_pricing() -> InternalPricingSettings:
    """The internal pricing group's starting values: rate floor 175, Upwork fee 10, no labor cost rates."""
    return InternalPricingSettings()


def signature_visuals() -> VisualsSettings:
    """The owner's own cover prompt, and what every workspace starts with (settings_store.DEFAULT_VISUAL_PRESET)."""
    return VisualsSettings(style_prompt=prompts.SIGNATURE_STYLE_PROMPT, scene_direction=prompts.SIGNATURE_SCENE_DIRECTION)


def seed_settings(session: Session | None = None) -> OrgSettings:
    """The internal organization's starting document: the default profile, with the commercial, internal pricing,
    identity, contract and document-defaults groups from their seeds (the compatibility read through `session`, for the session's organization)."""
    settings = from_profile(DEFAULT_PROFILE, seed_commercial(session))
    return settings.model_copy(update={"internal_pricing": seed_internal_pricing(), "visuals": signature_visuals()})


def _seed_colors() -> BrandColors:
    return BrandColors(primary=design_tokens.BASE_COLORS["navy"], accent=design_tokens.BASE_COLORS["blue"],
                       highlight=design_tokens.BASE_COLORS["orange"])


def seed_identity() -> IdentitySettings:
    """The internal organization's identity: Hoyack's name, address, website, footer, palette and signature."""
    return IdentitySettings(
        prepared_by=SEED_PREPARED_BY, legal_name="Hoyack, LLC",
        address_lines=["118 Broadway", "Suite 221", "San Antonio, Texas 78205"], website="www.hoyack.com",
        footer="Hoyack, LLC · Confidential", logo_light=None, logo_dark=None, colors=_seed_colors(),
        signature=HOYACK_SIGNATURE.model_copy(deep=True), signature_history=[], address_history=[],
    )


def _seed_msa_fields() -> MsaFieldSettings:
    return MsaFieldSettings(
        governing_law_state="Texas", forum_location="Bexar County, Texas", initial_term_months=12,
        renewal_term_months=12, termination_notice_days=30, transition_assistance_days=30,
        strategic_extension_months=6, material_transition_percent=25, project_manager=SEED_PREPARED_BY,
    )


def seed_contract() -> ContractSettings:
    """The internal organization's contract defaults: the 2026 MSA and today's placeholder values."""
    return ContractSettings(default_msa_template=SEED_MSA_TEMPLATE, msa_field_defaults=_seed_msa_fields())


def seed_document_defaults() -> DocumentDefaults:
    """What a new proposal started with before these were settings (the Proposal model's column defaults)."""
    return DocumentDefaults(
        proposal_template="default", document_profile="general", bidding_methodology="sfp", pricing_method="auto",
        upwork_safe=False, include_charts=True, include_glance=True, include_visuals=True,
        hide_scope_limitations=False, source_backed=False,
    )


def neutral_identity() -> IdentitySettings:
    """A client or partner organization's identity: blanks the organization fills in, with the seed palette."""
    return IdentitySettings(
        prepared_by=NEUTRAL_PROFILE.prepared_by, legal_name="", address_lines=[], website=None, footer="",
        logo_light=None, logo_dark=None, colors=_seed_colors(), signature=None, signature_history=[],
        address_history=[],
    )


def neutral_contract() -> ContractSettings:
    """A client or partner organization's contract defaults: no MSA, no governing law, forum or project manager; the
    numeric terms are the seed's."""
    fields = _seed_msa_fields().model_copy(update={"governing_law_state": "", "forum_location": "", "project_manager": ""})
    return ContractSettings(default_msa_template=NO_MSA, msa_field_defaults=fields)
