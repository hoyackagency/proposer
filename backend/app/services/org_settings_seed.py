"""The seed of the organization settings: the values a settings document starts from (Unified Settings step 5).

These are the only home of the commercial and internal pricing defaults; the groups in app.schemas.org_settings have
no Python defaults of their own. Each value is the literal the code used before it became a setting. The weekly pace
and the short-bid cutoff are the one exception: they are read from the organization's active `proposal_writer` agent
config when it holds a usable value there (the compatibility read). Alembic 0027 keeps a frozen copy of these values
and of that rule.
"""

import math
from uuid import UUID

from sqlmodel import Session

from app.schemas.org_settings import (
    CommercialSettings, FixedPriceTerms, HourlyTerms, InternalPricingSettings, MethodPaymentTerms, OrgSettings,
    SubscriptionTerms, from_profile,
)
from app.schemas.quote import QuoteTerms
from app.services.profile_defaults import DEFAULT_PROFILE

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


def seed_settings(session: Session | None = None) -> OrgSettings:
    """The internal organization's starting document: the default profile, with the commercial and internal pricing
    groups from their seeds (the compatibility read through `session`, for the session's organization)."""
    settings = from_profile(DEFAULT_PROFILE, seed_commercial(session))
    return settings.model_copy(update={"internal_pricing": seed_internal_pricing()})
