"""The commercial defaults as the writers resolve them (Unified Settings step 5).

The billing rate a price uses is the request's override, then the proposal's override, then the client's rate, then
the organization's default billing rate (Settings, Proposals, Commercial). An empty one passes to the next; the first
that is set decides, and a rate of 0 means the owner does not show prices. When none of them applies the request is
refused with BILLING_RATE_MISSING: no writer ever picks a rate of its own.

A proposal whose prices the person types (app.services.estimates.store) needs no rate and uses none: its rate reads as 0
whatever the levels say, so nothing is ever priced from hours.

A proposal's validity date (its valid_until, by validity_mode) is one of three: "default" is stamped once, at its first
persisted export, when the organization sets a validity period, and a preview, an export that is not persisted, a later
export and a later change of the setting leave it as it is; "date" is a day a person chose, which no export changes;
"off" states none, ever. A marketplace proposal states none either. "Today" is one day everywhere (zone_for): the
workspace's where it chose a time zone, else the day of the person who makes the request. With neither it is the
server's, and a last valid day is over only once it has ended everywhere (earliest_open_day).
"""

import json
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from typing import Callable, Literal, TypeVar
from zoneinfo import ZoneInfo

from sqlalchemy.orm import object_session
from sqlmodel import Session

from app.models import Client, Proposal
from app.schemas.org_settings import CommercialSettings
from app.schemas.payment_terms import PaymentTerms
from app.services.estimates.store import types_prices
from app.services import person_zone
from app.services.pricing.planning import PlanningPricingError
from app.services.settings_store import get_org_settings, organization_for

T = TypeVar("T")

LAST_PLACE = timezone(timedelta(hours=-12))  # where on Earth a day ends last

PriceChoiceLevel = Literal["proposal", "client", "workspace"]

# What the client reads where the price would be. The contract's fees are the proposal's Pricing text, so this also
# states that no fee is due yet. Hidden never means free: no text for a hidden price may say so.
PRICES_NOT_SHOWN = (
    "The price for this work is not stated here. It will be agreed in writing before the work starts, and no fee is due "
    "for this work until then."
)
SUPPORT_PRICE_NOT_SHOWN = "Ongoing support is available. Its price will be agreed in writing."

# The writer's instruction when the person types the prices. No step may size or price the work.
TYPED_PRICES_WRITER_RULE = (
    "The firm sets the prices of this proposal itself, and the application lists them. State no price, rate, fee, total, "
    "deposit, discount or budget comparison for our work, and do not suggest one. State no hours, no hour range and no "
    "number of people or days of effort. Do not say a price is missing or pending, and do not say the work is free. "
    "Describe the scope, what is delivered and the risks only. Items listed with their own price are shown by the "
    "application; do not repeat their amounts."
)
TYPED_PRICES_LINE = "Prices are listed in the quote summary below."

# The writer's instruction when prices are hidden. It replaces the rate, budget and fixed-price rules.
HIDDEN_PRICES_WRITER_RULE = (
    "The owner has chosen not to show prices in this proposal. State no price, rate, fee, total, deposit, discount or "
    "budget comparison for our work. Do not say the work is free or at no charge. Do not say a price is missing or "
    "pending. Describe scope, hours and timeline only. Items listed with their own price are shown by the application; "
    "do not repeat their amounts."
)

BILLING_RATE_MISSING = (
    "No billing rate applies to this proposal. Set the default billing rate in Settings, under Proposals, Commercial, "
    "or set a rate on the client. You can also type the prices yourself, or enter 0 to hide prices."
)
MARKETPLACE_RATE_MISSING = "This marketplace needs an hourly rate. Set one for this bid, or in Settings."


class BillingRateMissing(PlanningPricingError):
    """No billing rate applies: no override, no client rate and no organization default. The planning routes answer
    a PlanningPricingError with 422 already; the write routes answer this one with 422 too."""

    def __init__(self, marketplace: bool = False) -> None:
        super().__init__(MARKETPLACE_RATE_MISSING if marketplace else BILLING_RATE_MISSING)


def resolve_billing_rate(commercial: CommercialSettings, client: Client | None, proposal: Proposal | None,
                         override: float | None = None) -> float:
    """The request override, then the proposal's override, then the client's rate, then the organization default.
    An empty value at any step passes to the next; 0 is an answer, and means prices are not shown. Where the person types
    the prices no rate counts, and it is 0."""
    if types_prices(proposal):
        return 0.0
    for rate in (override, proposal.billing_rate_override if proposal is not None else None,
                 client.billing_rate if client is not None else None, commercial.default_billing_rate):
        if rate is not None:
            return float(rate)
    raise BillingRateMissing(marketplace=proposal is not None and is_marketplace(proposal))


def billing_rate_for(session: Session, client: Client | None, proposal: Proposal | None,
                     override: float | None = None) -> float:
    """resolve_billing_rate with the commercial settings of the proposal's organization (None: the session's)."""
    return resolve_billing_rate(get_org_settings(session, proposal).commercial, client, proposal, override)


def level_rates(session: Session, proposal: Proposal) -> dict[PriceChoiceLevel, float | None]:
    """The rate at each level a proposal takes one from, first to last; None where the level has none."""
    client = session.get(Client, proposal.client_id)
    return {
        "proposal": proposal.billing_rate_override,
        "client": client.billing_rate if client is not None else None,
        "workspace": get_org_settings(session, proposal).commercial.default_billing_rate,
    }


def hides_prices_now(session: Session, proposal: Proposal) -> PriceChoiceLevel | None:
    """The live choice: the level whose rate of 0 hides prices, or None when prices show or no level has a rate.

    An empty rate passes to the next level; 0 is an answer, as any other number is. It reads the settings as they are
    now, so it is for work with no draft and for comparing a draft with the settings; a written draft keeps its own
    choice (draft_hides_prices). It knows nothing of a rate sent with one write, or of an adopted engine offer, whose
    price is never hidden: the caller checks for that offer first. Typed prices are no hidden price."""
    if types_prices(proposal, session):
        return None
    for level, rate in level_rates(session, proposal).items():
        if rate is not None:
            return level if rate == 0 else None
    return None


def draft_hides_prices(draft: object | None) -> bool:
    """The choice saved with a draft (PricingCostModel.prices_hidden). False with no draft or no pricing model."""
    model = getattr(draft, "pricing_model", None)
    return model is not None and model.prices_hidden


def draft_types_prices(draft: object | None) -> bool:
    """The person typed this draft's prices, as quote items: it has no hours and no price of its own."""
    model = getattr(draft, "pricing_model", None)
    return model is not None and model.prices_typed


def estimate_hides_prices(pricing: object | None) -> bool:
    """A saved estimate made at a rate of 0: its money is 0 because prices are hidden, not because the work is free."""
    stored = json.loads(getattr(pricing, "value_outputs_json", None) or "{}")
    return isinstance(stored, dict) and stored.get("prices_hidden") is True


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


def org_default_terms(commercial: CommercialSettings, method: str) -> PaymentTerms | None:
    """The organization's default payment terms for a pricing method (Settings, Proposals, Commercial): the hourly
    terms for time and materials, value pricing and licence work, the fixed-price deposit and due days for fixed
    price. Subscription has none here: its terms need the cost model's monthly fee (see the writer's _method_terms)."""
    terms = commercial.payment_terms
    if method == "fixed_price":
        return PaymentTerms(type="net", advance_percent=terms.fixed_price.deposit_percent, net_days=terms.fixed_price.net_days)
    if method == "subscription":
        return None
    return PaymentTerms(type="deposit_monthly", advance_percent=terms.hourly.advance_percent, net_days=terms.hourly.net_days)


def hourly_terms_sentence(commercial: CommercialSettings) -> str:
    """The "Payment terms: ..." sentence of the organization's hourly terms, as the writer prints them."""
    from app.services.proposal_writer_service import _structured_payment_terms  # the writer imports this module

    return _structured_payment_terms(org_default_terms(commercial, "t_and_m"))


def subscription_prompt_sentence(commercial: CommercialSettings) -> str:
    """The subscription sentence the writer states before the pricing model has set the monthly fee."""
    from app.services.identity import in_export_voice

    return in_export_voice("Payment terms: Hoyack will invoice a flat monthly fee (amount set by the pricing model) at the start "
                           f"of each month; invoices are due within {commercial.payment_terms.subscription.net_days} days.")


def planning_deposit_fraction(commercial: CommercialSettings) -> float:
    """The planning engagement's deposit as a fraction of its fixed fee: the organization's fixed-price deposit."""
    return commercial.payment_terms.fixed_price.deposit_percent / 100


def zone_for(commercial: CommercialSettings) -> str | None:
    """The time zone whose day counts, for every day a person or a client reads (a file's "Prepared" day, the day a
    proposal is accepted, the today a last day or a start date is compared with): the workspace's where it chose one
    (Settings, Commercial), else the zone of the person who makes the request (person_zone), else None."""
    return commercial.time_zone or person_zone.current()


def today_for(commercial: CommercialSettings) -> date:
    """The day it is in the zone that counts (zone_for); the server's day while there is none."""
    zone = zone_for(commercial)
    return datetime.now(ZoneInfo(zone)).date() if zone else date.today()


def workspace_today(session: Session, owner) -> date:
    return today_for(get_org_settings(session, owner).commercial)


def open_day_for(commercial: CommercialSettings) -> date:
    """The earliest last valid day that still counts: today in the zone that counts (zone_for). While there is none, the
    day it still is somewhere, so no one's last day is cut short: at 7 pm in Chicago the server's day is already the next
    one."""
    zone = zone_for(commercial)
    return datetime.now(ZoneInfo(zone) if zone else LAST_PLACE).date()


def earliest_open_day(session: Session, owner) -> date:
    return open_day_for(get_org_settings(session, owner).commercial)


def _zone_of(proposal: Proposal) -> str | None:
    session = object_session(proposal)
    return zone_for(get_org_settings(session, proposal).commercial) if session is not None else person_zone.current()


def workspace_now(proposal: Proposal) -> datetime:
    """The moment a file's cover and version history state, in the zone that counts (zone_for). While there is none it is
    the server's, but not yet the day after the file's own last valid day while that one is still open (last_day_there)."""
    if zone := _zone_of(proposal):
        return datetime.now(ZoneInfo(zone))
    now, there = datetime.now(), datetime.now(LAST_PLACE)
    return now - timedelta(days=1) if last_day_there(proposal, now.date().isoformat(), there.date().isoformat()) else now


def last_day_there(proposal: Proposal, server_day: str, open_day: str) -> date | None:
    """The last valid day the files state, when `server_day` is the day after it, `open_day` (the earliest day it still was
    somewhere at that moment) is not, and no time zone is known: it may well be that day where the person is, so a file
    says it was prepared then. None otherwise. The days are YYYY-MM-DD."""
    last = printed_valid_until(proposal)
    if last is None or open_day > last.isoformat() or server_day != (last + timedelta(days=1)).isoformat() or _zone_of(proposal):
        return None
    return last


def is_marketplace(proposal: Proposal) -> bool:
    """The one test for a proposal sent through a freelance marketplace, which has its own terms, dates and payments.
    A job-finder bid always carries the marketplace-safe mark; a private draft is one by definition."""
    return bool(getattr(proposal, "upwork_safe", False) or getattr(proposal, "membership_id", None))


def own_validity(proposal: Proposal) -> str:
    """What a formal bid says itself of how long it holds. A draft written with it prints it instead of our date."""
    if proposal.proposal_template != "gov":
        return ""
    return str(proposal.bid_context.get("validity_period") or "").strip()


def default_validity_days(commercial: CommercialSettings) -> int | None:
    """The days the workspace gives a proposal; None while it sets none or has switched expiration off."""
    return None if commercial.validity_off else commercial.validity_days


def printed_valid_until(proposal: Proposal | None) -> date | None:
    """The last valid day the client's files state; None when they state none."""
    if proposal is None or is_marketplace(proposal) or getattr(proposal, "validity_mode", "default") == "off":
        return None
    return getattr(proposal, "valid_until", None)


def planned_valid_until(commercial: CommercialSettings, proposal: Proposal, *, today: date) -> date | None:
    """The date the files state if the proposal is exported today."""
    if proposal.valid_until is not None or proposal.validity_mode != "default" or is_marketplace(proposal):
        return printed_valid_until(proposal)
    days = default_validity_days(commercial)
    return None if days is None else today + timedelta(days=days)


def is_expired(proposal: Proposal, *, open_day: date) -> bool:
    """After its last valid day, which counts whole (`open_day`: earliest_open_day). An accepted proposal does not
    expire."""
    last = printed_valid_until(proposal)
    return last is not None and last < open_day and proposal.status != "accepted"


def passed_date(proposal) -> date | None:
    """The proposal's expiration date, once it has passed; None otherwise. A saved export with a chosen date does not
    get as far as its check (offers.export_guard), so for that one only a dry run says it."""
    if not isinstance(proposal, Proposal) or printed_valid_until(proposal) is None:
        return None
    session = object_session(proposal)
    open_day = earliest_open_day(session, proposal) if session is not None else datetime.now(LAST_PLACE).date()
    return proposal.valid_until if is_expired(proposal, open_day=open_day) else None


def stamp_valid_until(session: Session, proposal: Proposal, *, today: date) -> date | None:
    """The proposal's validity date. When it is on the workspace default, has none and its organization sets a validity period (Settings,
    Proposals, Commercial), it becomes `today` plus that many days, set and flushed but not committed: the export's
    save (export_check.gate.finish) commits it with the document row, and an export that is blocked or fails takes it
    back (unstamped_on_failure). Otherwise nothing changes."""
    if proposal.valid_until is None:
        planned = planned_valid_until(get_org_settings(session, proposal).commercial, proposal, today=today)
        if planned is not None:
            proposal.valid_until = planned
            session.add(proposal)
            session.flush()
    return proposal.valid_until


def unstamped_on_failure(export: Callable[..., T]) -> Callable[..., T]:
    """Wraps an export taking (session, proposal or proposal id, ...): a validity date it stamped on a proposal that
    had none is taken back when the export raises (a blocked export, a failed render, a failed save). Only a persisted
    export fixes the date."""
    @wraps(export)
    def wrapper(session: Session, target, *args, **kwargs) -> T:
        proposal = target if isinstance(target, Proposal) else session.get(Proposal, target)
        unstamped = proposal is not None and proposal.valid_until is None and proposal.validity_mode == "default"
        try:
            return export(session, target, *args, **kwargs)
        except BaseException:
            if unstamped and proposal.valid_until is not None:
                _take_back_stamp(session, proposal)
            raise
    return wrapper


def _take_back_stamp(session: Session, proposal: Proposal) -> None:
    """Clear a stamp the failed export set. Committed, since a commit between the stamp and the failure may have
    saved it; when the session cannot commit, its rollback drops the uncommitted stamp instead."""
    proposal.valid_until = None
    try:
        session.add(proposal)
        session.commit()
    except Exception:
        session.rollback()


def validity_sentence(proposal: Proposal | None) -> str | None:
    """The sentence a stamped proposal's pricing ends on, or None when it has no validity date."""
    day = printed_valid_until(proposal)
    return None if day is None else f"This proposal is valid until {day:%B %-d, %Y}."
