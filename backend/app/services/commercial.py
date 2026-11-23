"""The commercial defaults as the writers resolve them (Unified Settings step 5).

The billing rate a price uses is the request's override, then the proposal's override, then the client's rate, then
the organization's default billing rate (Settings, Proposals, Commercial). When none of them applies the request is
refused with BILLING_RATE_MISSING: no writer ever picks a rate of its own.
"""

from sqlmodel import Session

from app.models import Client, Proposal
from app.schemas.org_settings import CommercialSettings
from app.services.pricing.planning import PlanningPricingError
from app.services.settings_store import get_org_settings, organization_for

BILLING_RATE_MISSING = (
    "No billing rate applies to this proposal. Set the default billing rate in Settings, under Proposals, Commercial, "
    "or set a rate on the client."
)


class BillingRateMissing(PlanningPricingError):
    """No billing rate applies: no override, no client rate and no organization default. The planning routes answer
    a PlanningPricingError with 422 already; the write routes answer this one with 422 too."""

    def __init__(self) -> None:
        super().__init__(BILLING_RATE_MISSING)


def resolve_billing_rate(commercial: CommercialSettings, client: Client | None, proposal: Proposal | None,
                         override: float | None = None) -> float:
    """The request override, then the proposal's override, then the client's rate, then the organization default.
    A zero or missing value at any step is skipped, as before."""
    for rate in (override, proposal.billing_rate_override if proposal is not None else None,
                 client.billing_rate if client is not None else None, commercial.default_billing_rate):
        if rate:
            return float(rate)
    raise BillingRateMissing()


def billing_rate_for(session: Session, client: Client | None, proposal: Proposal | None,
                     override: float | None = None) -> float:
    """resolve_billing_rate with the commercial settings of the proposal's organization (None: the session's)."""
    return resolve_billing_rate(get_org_settings(session, proposal).commercial, client, proposal, override)


def plain_number(value: float) -> int | float:
    """A number as prompt text writes it: 125.0 is 125, 162.5 stays 162.5."""
    return int(value) if float(value).is_integer() else value


def apply_support_default(session: Session, proposal: Proposal, *, sent: bool) -> None:
    """Sets the proposal's support percent from its organization's default (Settings, Proposals, Commercial) unless the
    request sent the field: an explicit null means "not offered" and a number is kept as sent. Call it before the first
    commit, as stamp_new_proposal is. A proposal not yet flushed has no organization when the session is scoped (the
    before-flush hook assigns the session's), so a missing one resolves to the session's."""
    if sent:
        return
    organization_id = organization_for(session, proposal.organization_id)
    proposal.support_annual_percent = get_org_settings(session, organization_id).commercial.default_support_annual_percent
