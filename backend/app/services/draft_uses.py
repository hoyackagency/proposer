"""What the written draft holds for its signer, its prices and its payment terms: the panel "What this proposal uses".

A draft keeps these from the day it was written, so the settings do not say what the next file says. Each value is read
back from the text an export prints (the draft bound to the automatic price it prints, under the proposal's identity), and
never from a figure stored beside that text, which a person may have edited since. A value that cannot be read there is
None ("As written in the draft"): nothing is guessed. What a new draft would use is said only where it differs.

Read only, and no page fails over it. It states the prices the client reads: no cost, and no price a draft hides.
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import NamedTuple

from sqlmodel import Session

from app.models import Client, Proposal
from app.schemas.gov import GovProposalDraft
from app.schemas.payment_terms import UPWORK_TYPES, PaymentTerms
from app.schemas.proposal import DraftUse, DraftUses
from app.schemas.proposal_writer import ProposalDraft, ProposalWriterRequest
from app.services import engine_pricing
from app.services.commercial import PRICES_NOT_SHOWN, draft_types_prices, level_rates
from app.services.engagement import own_rates, pricing_terms_paragraph, terms_from_pricing_text
from app.services.estimates import calc, methods
from app.services.estimates.store import types_prices
from app.services.identity import current_identity, identity_for, identity_scope
from app.services.layout.overrides import is_signature_start
from app.services.quote import has_quote
from app.services.settings_store import get_org_settings

LOGGER = logging.getLogger(__name__)

NO_BLOCK = "No signature block"
NOT_SHOWN = "Prices are not shown"
ITEMS_SHOWN = "The price of the work is not shown. Your quote items show theirs."
AUTOMATIC = "An automatic price"
TYPED = "The prices you type"
OWN_RATES = "Hours, each line at its own rate"
BID_PRICES = "The bid’s price schedule"
MARKETPLACE_TERMS = "The marketplace’s own terms"
NO_TERMS_SHOWN = "Not stated while prices are not shown"
ITEMS_TERMS = "Not stated for the work while its price is not shown"
NO_BID_TERMS = "None stated in the bid"

_AMOUNT = re.compile(r"\$\d[\d,]{0,14}(?:\.\d{1,2})?")
_AT_EACH_MILESTONE = re.compile(r"invoice (\d{1,3}(?:\.\d{1,2})?)% of each milestone at its start")
_DUE_WITHIN = re.compile(r"[Ii]nvoices are due within (\d{1,3}) days")
# What our own sentences without a deposit say of one, and of an amount; and the words of money paid ahead. They are looked
# for in small letters only, as a workspace's name may hold them.
_OWN_WORDS = re.compile(r"will not invoice a project deposit|will not exceed \$[\d,.]{1,20}")
_AHEAD = re.compile(r"[%$]|\b(?:percent|deposit|advance|retainer|up[ -]?front|before|signing|signature|half|third|quarter)\b")
_BLOCK_START = re.compile(r"^-\w", re.M)


class _Price(NamedTuple):
    words: str
    kind: str  # hidden, automatic, planning, or the pricing method: t_and_m, fixed_price, subscription
    rate: Decimal | None = None


def draft_uses(session: Session, proposal: Proposal) -> DraftUses | None:
    """The signer, prices and payment of the proposal's current draft; None when it has no draft to export."""
    from app.services import proposal_writer_service as writer

    try:
        draft = writer.latest_proposal_draft(session, proposal.id)
    except ValueError:  # a bid that is still being written, or whose writing failed
        return None
    except Exception as exc:  # noqa: BLE001 - a row that holds no draft at all: the page does not fail over it
        LOGGER.warning("draft_uses proposal=%s %s", proposal.id, type(exc).__name__)
        return None
    if draft is None:
        return None
    try:
        with identity_scope(identity_for(session, proposal=proposal)):
            if isinstance(draft, GovProposalDraft):
                return _of_bid(session, proposal, draft)
            planning = writer.is_planning_run(writer._latest_writer_run(session, proposal.id))
            return _of_draft(session, proposal, draft, planning=planning)
    except Exception as exc:  # noqa: BLE001 - logged, never raised
        LOGGER.warning("draft_uses proposal=%s %s", proposal.id, type(exc).__name__)
        return DraftUses()


def _use(value: str | None, new: str | None) -> DraftUse:
    return DraftUse(value=value, new_drafts_use=new if new != value else None)


def _of_draft(session: Session, proposal: Proposal, draft: ProposalDraft, *, planning: bool) -> DraftUses:
    bound = engine_pricing.bind_standard(session, proposal, draft)
    automatic = bound is not draft
    price = _printed_price(proposal, bound, automatic=automatic)
    # An automatic price that is out of date must be settled first: until then nobody can say what a new draft would use.
    new = None if engine_pricing.stale_reason(session, proposal, draft) else _price_now(
        session, proposal, automatic=automatic, planning=planning)
    differs = price and new and (price.kind, price.rate) != (new.kind, new.rate)
    return DraftUses(signed_by=_signed_by(session, proposal, draft),
                     prices=_use(price and price.words, new.words if differs else None),
                     payment=_payment(session, proposal, bound, price, new, automatic=automatic, planning=planning))


# The signer

def _signed_by(session: Session, proposal: Proposal, draft: ProposalDraft) -> DraftUse:
    from app.services.document_service import _upwork_safe_text

    if proposal.membership_id is not None:
        return DraftUse(value="The applicant")
    signature = current_identity().settings.signature
    today = signature.name if signature is not None else NO_BLOCK
    text = _upwork_safe_text(draft.executive_summary, proposal, session.get(Client, proposal.client_id))
    printed = _signer_in(text)
    if printed is None and signature is None and _signer_in(draft.executive_summary) is not None:
        printed = NO_BLOCK  # the block it was written with is left out of a file while the workspace has no signer
    if printed is None:  # no block of ours: nobody signed it, or it closes in its own words
        never = proposal.upwork_safe and (draft.short_bid or draft.short_upwork_summary)  # a short bid never has one
        return DraftUse(value=NO_BLOCK if _unsigned(text) else None,
                        new_drafts_use=None if signature is None or never or today in text else today)
    return _use(printed, today)


def _unsigned(summary: str) -> bool:
    """The letter ends in a sentence. One that somebody signed ends in a name, a title or a way to reach them, or has the
    first line of a block we no longer know."""
    return summary.rstrip(" \n*_)\"”’").endswith((".", "!", "?")) and not _BLOCK_START.search(summary)


def _signer_in(summary: str) -> str | None:
    """The name of the last signature block the workspace knows in the text."""
    line = next((line for line in reversed(summary.split("\n")) if is_signature_start(line)), None)
    return line.strip().removeprefix("-") if line is not None else None


# The prices

def _rows(text: str) -> dict[str, set[str]]:
    """The values of each two-column table row of a Pricing text, by its label."""
    rows: dict[str, set[str]] = {}
    for line in text.split("\n"):
        cells = [cell.strip() for cell in line.strip().split("|")]
        if len(cells) == 4 and not cells[0] and not cells[3]:
            rows.setdefault(cells[1], set()).add(cells[2])
    return rows


def _amount(text: str) -> Decimal | None:
    return Decimal(text[1:].replace(",", "")) if _AMOUNT.fullmatch(text) else None


def _dollars(amount: Decimal) -> str:
    return f"${amount:,.0f}" if amount == amount.to_integral_value() else f"${amount:,.2f}"


def _hidden(proposal: Proposal) -> _Price:
    return _Price(ITEMS_SHOWN if has_quote(proposal) else NOT_SHOWN, "hidden")


def _printed_price(proposal: Proposal, draft: ProposalDraft, *, automatic: bool) -> _Price | None:
    if draft_types_prices(draft):
        return _Price(TYPED, "typed")
    if PRICES_NOT_SHOWN in draft.pricing:
        return _hidden(proposal)
    rows = _rows(draft.pricing)

    def printed(*labels: str, unit: str = "") -> Decimal | None:
        values = set().union(*(rows.get(label, set()) for label in labels))
        return _amount(values.pop().removesuffix(unit)) if len(values) == 1 else None

    if automatic:
        total = printed("Total price")
        return _Price(f"{AUTOMATIC} of {_dollars(total)}" if total is not None else AUTOMATIC, "automatic")
    rate = printed("Hourly rate", "Blended billing rate", "Billing rate", unit="/hr")
    if rate is None:
        return _Price(OWN_RATES, "own_rates") if draft.pricing_model is not None and own_rates(draft.pricing_model) else None
    hourly = f"{_dollars(rate)} an hour"
    # A row that is there decides. One a person put into words is not read past, as if only the rate were left.
    for label, kind in (("Fixed planning fee", "planning"), ("Fixed price", "fixed_price")):
        if label in rows:
            fixed = printed(label)
            return _Price(f"A {label.lower()} of {_dollars(fixed)}, at {hourly}", kind, rate) if fixed is not None else None
    if fees := rows.get("Monthly fee"):
        amount, _, months = (fees.pop() if len(fees) == 1 else "").partition("/month for ")
        monthly = _amount(amount) if months else None
        return _Price(f"{_dollars(monthly)} a month for {months}, at {hourly}", "subscription", rate) if monthly is not None else None
    model = draft.pricing_model
    return _Price(hourly, "subscription" if model is not None and model.pricing_method == "subscription" else "t_and_m", rate)


def _price_now(session: Session, proposal: Proposal, *, automatic: bool, planning: bool) -> _Price | None:
    """The price a new draft would be written with: the proposal's rate, the client's, then the workspace's. None while
    none can be written."""
    from app.services import proposal_writer_service as writer

    if automatic:
        return _Price(AUTOMATIC, "automatic")
    if not planning and types_prices(proposal, session):
        return _Price(TYPED, "typed")
    rate = next((rate for rate in level_rates(session, proposal).values() if rate is not None), None)
    if rate is None or (planning and rate == 0):  # a planning fee cannot be hidden
        return None
    if rate == 0:
        return _hidden(proposal)
    if not planning and (used := methods.used(session, proposal)) is not None and calc.own_rates(*used[:2]):
        return _Price(OWN_RATES, "own_rates")
    rate = round(Decimal(str(rate)), 2)
    hourly = f"{_dollars(rate)} an hour"
    if planning:
        return _Price(hourly, "planning", rate)
    method = writer.effective_pricing_method(None, proposal, writer._proposal_campaigns(proposal))
    if method == "fixed_price":
        return _Price(f"A fixed price at {hourly}", method, rate)
    if method == "subscription":
        return _Price(f"A monthly fee at {hourly}", method, rate)
    return _Price(hourly, "t_and_m", rate)


# The payment terms

def _days(count: int) -> str:
    return f"{count} day{'' if count == 1 else 's'}"


def _terms_words(terms: PaymentTerms, *, marketplace: bool) -> str:
    """Structured terms in the words of the panel."""
    due = f" Due in {_days(terms.net_days)}." if terms.net_days else ""
    share = f"{terms.advance_percent:g}%"
    if terms.type in UPWORK_TYPES:
        if marketplace:
            return MARKETPLACE_TERMS
        return (f"{share} of each milestone in advance, the rest in escrow." if terms.advance_percent else
                "Each milestone is paid through escrow.")
    if terms.type == "monthly_fee":
        months = f"{terms.term_months} month{'' if terms.term_months == 1 else 's'}"
        return f"{_dollars(Decimal(str(terms.monthly_amount)))} a month for {months}.{due}"
    if terms.type == "deposit_monthly":
        return f"{share} in advance (hourly).{due}" if terms.advance_percent else f"Nothing in advance (hourly).{due}"
    if terms.type == "substantial_completion":
        rest = "when the work is substantially complete"
        return f"{share} deposit, the rest {rest}.{due}" if terms.advance_percent else f"{rest.capitalize()}.{due}"
    days = _days(terms.net_days or 30)
    return f"{share} deposit, then {days} (fixed price)." if terms.advance_percent else f"No deposit, {days} (fixed price)."


def _printed_terms(text: str) -> str | None:
    """The terms a Pricing text states, when it states them in our own sentences."""
    sentence = pricing_terms_paragraph(text) or ""
    terms = terms_from_pricing_text(sentence)
    if terms is not None:
        # The parser reads a deposit it does not recognize as none. Only a sentence that speaks of none says there is none.
        if terms.type in ("deposit_monthly", "net", "substantial_completion") and not terms.advance_percent \
                and _AHEAD.search(_OWN_WORDS.sub("", sentence)):
            return None
        return _terms_words(terms, marketplace="Upwork" in sentence)
    if advance := _AT_EACH_MILESTONE.search(sentence):  # an automatic fixed price
        due = _DUE_WITHIN.search(sentence)
        return f"{advance.group(1)}% of each milestone in advance." + (f" Due in {_days(int(due.group(1)))}." if due else "")
    return None


def _payment(session: Session, proposal: Proposal, draft: ProposalDraft, price: _Price | None, new: _Price | None, *,
             automatic: bool, planning: bool) -> DraftUse:
    hidden = ITEMS_TERMS if has_quote(proposal) else NO_TERMS_SHOWN  # quote items state their own beside it
    if price is not None and price.kind == "hidden":
        value = hidden
    elif proposal.membership_id is not None:
        value = MARKETPLACE_TERMS
    else:
        value = _printed_terms(draft.pricing)
    if value is None or new is None or planning:
        return DraftUse(value=value)
    if new.kind == "hidden":
        return _use(value, hidden)
    if proposal.membership_id is not None:
        return _use(value, MARKETPLACE_TERMS)
    if automatic:
        return _use(value, _printed_terms(engine_pricing.payment_terms_text(session, proposal, today=True)))
    return _use(value, _terms_now(session, proposal, draft.pricing))


def _terms_now(session: Session, proposal: Proposal, pricing: str) -> str | None:
    """The terms the writer would print today, with nothing typed for the write; None for a monthly fee that is due as the
    one in `pricing` is: its amount comes with each draft's own price."""
    from app.services import proposal_writer_service as writer

    _, resolved, _ = writer._terms_for_draft(None, ProposalWriterRequest(), proposal, session)
    if (words := _printed_terms(resolved.text)) is not None:
        return words
    due = get_org_settings(session, proposal).commercial.payment_terms.subscription.net_days
    written = terms_from_pricing_text(pricing)
    if written is not None and written.type == "monthly_fee" and written.net_days == due:
        return None
    return f"A monthly fee. Due in {_days(due)}."


# A formal bid

def _of_bid(session: Session, proposal: Proposal, draft: GovProposalDraft) -> DraftUses:
    """A bid states no signer of ours. Its prices are its own schedule, and its payment terms are the ones typed in the bid
    details when it was written; an automatic price is laid in at each export, with the details as they are now."""
    bound = engine_pricing.bind_gov(session, proposal, draft)
    section = next((section for section in bound.sections if section.id == "price_cost"), None)
    if section is None:
        return DraftUses()
    typed = str(proposal.bid_context.get("payment_terms") or "").strip()
    if bound is not draft:
        fees = _rows(section.content).get("Total price", set())
        fee = _amount(next(iter(fees))) if len(fees) == 1 else None
        now = typed or _printed_terms(engine_pricing.payment_terms_text(session, proposal, today=True))
        return DraftUses(prices=DraftUse(value=f"{AUTOMATIC} of {_dollars(fee)}" if fee is not None else AUTOMATIC),
                         payment=_use(typed or _printed_terms(section.content), now))
    written = draft.bid_context.payment_terms.strip()
    if written not in section.content:  # someone has edited the section since
        return DraftUses(prices=DraftUse(value=BID_PRICES))
    return DraftUses(prices=DraftUse(value=BID_PRICES), payment=_use(written or NO_BID_TERMS, typed or NO_BID_TERMS))
