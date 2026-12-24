"""What an offer allows: who grants it and what it may be, which saved exports are refused because the offer they state
cannot hold, how an accepted price is settled, and what no longer changes once the proposal was sent (17-11, 17-15).

`export_guard` runs before the validity date is stamped. `force` and the export check settings do not affect it. The math
and the words of an offer are in app/services/quote.py."""

import json
from datetime import date, datetime, timezone

from sqlmodel import Session

from app.core.auth import granting_person
from app.models import Proposal
from app.models.quote import QuoteLine
from app.schemas.offers import (Acceptance, AcceptanceWrite, LineOffer, LineOfferWrite, ProposalOffer,
                                ProposalOfferWrite)
from app.services import quote
from app.services.commercial import (earliest_open_day, is_expired, planned_valid_until,
                                     printed_valid_until, workspace_today)
from app.services.offer_templates import Refusal
from app.services.settings_store import get_org_settings


SENT_LOCK = "This proposal was sent, so what it shows can't change. Set it back to Draft to change it."
PERSON_ONLY = "A person has to grant a discount or a free item."
PERSON_PICKS = "A person has to say which offer the client accepted."
PERSON_CHANGES = ("This proposal has an offer or a recorded acceptance, so a person has to change its status, prices, items "
                  "and terms.")
PERSON_EXPORTS = ("This proposal has an offer or a recorded acceptance, so a signed-in person has to make the client's copy. "
                  "Open the proposal in Northstar and export it there.")
OFFER_CHANGED = "The offer changed after the last copy. Which one did the client accept?"
ACCEPTED_LOCK = "This proposal was accepted, so its offer can't change."
NOTHING_ENDS = "Nothing in this offer would end on that day. Add a discount, or a free item with its normal price shown, first."
NOTHING_REDUCED = "There is no project price and no one-time item for this discount yet."


def is_draft(proposal: Proposal) -> bool:
    """Whether what the proposal shows (graphs, the at-a-glance page, the cover) may still change. Every other status
    means it left: sent, pending, accepted, declined."""
    return (proposal.status or "draft") == "draft"


def require_person(proposal: Proposal | None, principal, words: str = PERSON_CHANGES) -> None:
    """With an offer or a recorded acceptance only a signed-in person changes the status, the template, a price, the items
    and terms, the engine price or the acceptance: they decide what was given away. Called by the routes with the STORED
    proposal, before anything of the request is applied. The app's own background work does not pass here. `words`: what
    the refusal says; the export has its own, since the client's copy states the offer."""
    if (proposal is not None and (quote.has_offer(proposal) or proposal.acceptance_json)
            and not granting_person(principal)[0]):
        raise Refusal(403, words, "person_required")


class OfferRefused(Exception):
    """A saved export, or an acceptance, refused with no override; a person clears it by changing the proposal or by
    answering. The routes answer 409."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _ends(proposal: Proposal) -> date | None:
    return proposal.offer.ends_on if proposal.offer is not None else None


def something_ends(proposal: Proposal) -> bool:
    """Whether an end date would change what the client pays: a discount, or a free item whose normal price is shown."""
    offer = proposal.offer
    return (offer is not None and offer.discount is not None) or any(
        line.offer is not None and line.offer.show_value for line in proposal.quote_lines)


def _outlives(last: date) -> str:
    return f"The offer ends after the proposal expires on {last:%B %-d}. Choose an earlier date, or extend the proposal."


def offer_problem(session: Session, proposal: Proposal, draft) -> tuple[str, str] | None:
    """(code, words) why a saved export of this proposal is refused for its offer, or None. `draft` is bound or None."""
    if not quote.has_offer(proposal) or proposal.status == "accepted":
        return None
    offer, ends = proposal.offer, _ends(proposal)
    if ends is not None:
        if ends < earliest_open_day(session, proposal):
            return "offer_ended", (f"This offer ended on {quote.day_text(ends)}. Extend it or remove it before you send a "
                                   "new copy.")
        commercial = get_org_settings(session, proposal).commercial
        last = planned_valid_until(commercial, proposal, today=workspace_today(session, proposal))
        if last is not None and ends > last:
            return "offer_outlives_proposal", _outlives(last)
    if offer is not None and offer.discount is not None:
        if refusal := quote.discount_refusal(proposal, draft):
            return refusal
        if quote.project_saving(proposal, draft) <= 0:
            return "offer_invalid", NOTHING_REDUCED
    terms = quote.effective_terms(proposal, draft)
    for line in proposal.quote_lines:
        if line.offer is not None and (words := _line_refusal(line, line.offer, terms)):
            return "offer_invalid", words
    return None


def _line_refusal(line: QuoteLine, offer: LineOfferWrite, terms) -> str | None:
    if line.optional or line.billing == "usage":
        return f"{line.name} is not part of the price (it is optional or billed by use), so it cannot be free."
    if line.billing != "one_time" and not offer.show_value and terms.renewal != "end":
        return (f"{line.name} goes on after its first term, and then it is no longer free. Show its normal price, so the "
                "client knows what it will cost.")
    return None


def export_guard(proposal: Proposal, *, open_day: date, session: Session | None = None) -> None:
    """Refuses a chosen date that has passed, and with `session` an offer that cannot hold. A passed default date is a
    warning of the export check, not a refusal."""
    if proposal.validity_mode == "date" and is_expired(proposal, open_day=open_day):
        raise OfferRefused("proposal_expired", f"This proposal expired on {proposal.valid_until:%B %-d, %Y}. "
                                               "Choose a new date or remove it.")
    if session is not None and quote.has_offer(proposal):
        from app.services.quote_view import bound_latest_draft  # deferred: it reaches this module

        if problem := offer_problem(session, proposal, bound_latest_draft(session, proposal)):
            raise OfferRefused(*problem)


def _stamp(grantor: str | None) -> dict:
    return {"granted_by": grantor, "granted_at": datetime.now(timezone.utc)}


def _save(session: Session, proposal: Proposal) -> None:
    """With the proposal's own change time, so a file older than the offer is known to be older."""
    proposal.updated_at = datetime.now(timezone.utc)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)


def drop_loose_end_date(proposal: Proposal) -> None:
    """An end date goes with the last thing it would end; it never waits for a later offer."""
    if proposal.offer is not None and not something_ends(proposal):
        proposal.offer_json = None


def set_project_offer(session: Session, proposal: Proposal, draft, data: ProposalOfferWrite, grantor: str | None) -> None:
    """Raises ValueError with the words a person reads."""
    if data.discount is not None and (refusal := quote.discount_refusal(proposal, draft)):
        raise ValueError(refusal[1])
    if data.ends_on is not None:
        if data.discount is None and not any(
                line.offer is not None and line.offer.show_value for line in proposal.quote_lines):
            raise ValueError(NOTHING_ENDS)
        if data.ends_on < earliest_open_day(session, proposal):
            raise ValueError("Choose today or a later date.")
        last = printed_valid_until(proposal)
        if last is not None and data.ends_on > last:
            raise ValueError(_outlives(last))
    empty = data.discount is None and data.ends_on is None
    proposal.offer_json = None if empty else ProposalOffer(**data.model_dump(), **_stamp(grantor)).model_dump_json()
    _save(session, proposal)


def set_line_offer(session: Session, proposal: Proposal, draft, line: QuoteLine, data: LineOfferWrite | None,
                   grantor: str | None) -> None:
    """Mark one item as free, or with None take the mark off: its normal price is back."""
    if data is not None and (words := _line_refusal(line, data, quote.effective_terms(proposal, draft))):
        raise ValueError(words)
    line.offer_json = LineOffer(**data.model_dump(), **_stamp(grantor)).model_dump_json() if data is not None else None
    session.add(line)
    drop_loose_end_date(proposal)
    _save(session, proposal)


def refuse_date_before_offer(proposal: Proposal, until: date | None) -> None:
    """A proposal may not expire before its offer ends."""
    ends = _ends(proposal)
    if until is not None and ends is not None and ends > until:
        raise ValueError(f"The offer on this proposal ends on {quote.day_text(ends)}. Choose that day or a later one, or "
                         "change the offer first.")


def _settle_version(session: Session, proposal: Proposal, draft, number: int, answer: AcceptanceWrite | None, *,
                    grantor: str | None, person: bool) -> bool:
    """Whether the client accepted this copy: its offer is the one that counts, and is put back when it was changed since.
    A person says so, or that the offer as it is now holds (False). Anything else that differs from the proposal now
    cannot be put back here, so it is refused."""
    from app.services import quote_view

    content = json.loads(quote_view.get_version(session, proposal, number).content_json)
    run_id = quote_view.draft_run_id(session, proposal) if draft is not None else None
    now = json.loads(quote.frozen_content(proposal, draft, run_id)[0])

    def bare(frozen: dict) -> dict:  # without the totals: they follow the offer
        return {"lines": [{k: v for k, v in line.items() if k != "offer"} for line in frozen["lines"]],
                **{key: frozen.get(key) for key in ("terms", "draft_run_id", "prices_hidden")}}

    if bare(content) != bare(now):
        raise OfferRefused("acceptance_version_differs", f"Version {number} had other items, prices or text than this "
                           "proposal has now. Put them back to what the client accepted, or export it again and have the client "
                           "accept the new copy.")
    stored = content.get("offer") or {}
    kept = {key: stored.get(key) for key in ("discount", "ends_on")}
    before = proposal.offer
    changed = kept != (before.model_dump(mode="json", include={"discount", "ends_on"}) if before is not None
                       else {"discount": None, "ends_on": None})
    lines = sorted(proposal.quote_lines, key=lambda line: (line.position, line.created_at, str(line.id)))
    frozen = content["lines"][len(content["lines"]) - len(lines):]  # after the lines worked out from hours
    marks = [(line, was.get("offer")) for line, was in zip(lines, frozen) if was.get("offer") != (
        line.offer.model_dump(mode="json", include={"kind", "show_value", "label"}) if line.offer else None)]
    if not changed and not marks:
        return True
    if answer is None or (answer.quote_version is None and not answer.current_offer):
        raise OfferRefused("acceptance_offer_changed", OFFER_CHANGED)
    if not person:
        raise PermissionError(PERSON_PICKS)
    if answer.current_offer:
        return False
    if changed:
        proposal.offer_json = (ProposalOffer.model_validate({**kept, **_stamp(grantor)}).model_dump_json()
                               if any(kept.values()) else None)
    for line, offer in marks:
        line.offer_json = LineOffer(**offer, **_stamp(grantor)).model_dump_json() if offer else None
        session.add(line)
    return True


def accept(session: Session, proposal: Proposal, answer: AcceptanceWrite | None, *, recorder: str | None,
           person: bool) -> None:
    """Settle the price the client accepted, before the status is saved (nothing is committed here). In time, the offer
    holds, also when it is recorded later. After its last day the caller says which price holds, and a person says which
    offer holds when it changed after the client's copy; the server never picks. With an offer on the proposal only a
    person gets here (require_person)."""
    from app.services import quote_view

    today = workspace_today(session, proposal)
    accepted_on = answer.accepted_on if answer is not None and answer.accepted_on is not None else today
    if accepted_on > today:
        raise ValueError("The day the client accepted cannot be in the future.")
    held = [] if proposal.proposal_template != "default" else quote_view.client_versions(session, proposal)
    offered = quote.has_offer(proposal) or bool(held and held[0].has_offer)
    version = answer.quote_version if answer is not None else None
    if version is not None and proposal.proposal_template == "default" and version not in [copy.number for copy in held]:
        raise ValueError(f"Version {version} of this proposal is not a copy the client was sent.")
    if version is None and offered and held:
        version = held[0].number  # the newest copy the client holds
    if answer is None and not offered:
        return  # as it always was
    proposal.acceptance_json = None  # an answer given before says nothing now
    draft = quote_view.bound_latest_draft(session, proposal)
    if version is not None and proposal.proposal_template == "default" and not _settle_version(
            session, proposal, draft, version, answer, grantor=recorder, person=person):
        version = None  # the offer as it is now, which no copy states
    price = None
    if proposal.proposal_template == "default" and quote.summary(proposal, draft).offers:
        ends, price = _ends(proposal), "offer"
        if (answer is None or answer.accepted_on is None) and ends is not None and earliest_open_day(session, proposal) <= ends < today:
            accepted_on = ends  # with no time zone set it is still the last day somewhere, so nobody is called late
        if ends is not None and accepted_on > ends:
            if answer is None or answer.price is None:
                raise OfferRefused("acceptance_needs_price", f"This offer ended on {quote.day_text(ends)}. Say when the "
                                   "client accepted, and whether the regular price or the offer price holds.")
            price = answer.price
    proposal.acceptance_json = Acceptance(accepted_on=accepted_on, price=price, quote_version=version,
                                          recorded_by=recorder, recorded_at=datetime.now(timezone.utc)).model_dump_json()
    session.add(proposal)
