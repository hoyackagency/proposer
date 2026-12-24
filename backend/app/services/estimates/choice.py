"""Reads and saves how a proposal's prices are made, and its low and high (app.services.estimates.store holds the rows)."""

from sqlmodel import Session

from app.models import Proposal
from app.schemas.estimates import (
    EstimateRead, HoursPartRead, HoursRangeRead, HoursRangeUpdate, HoursRowRead, PriceChoice,
)
from app.services.estimates import figures, store

BUSY = "This proposal is being written or reviewed. Change its prices when that is done."
GOV = "Formal bids price each item you list. Estimating methods are not used here."
OFFER = "This proposal uses a price from an estimate. Clear that price first, then type your own."
PLANNING = "A planning engagement has its own fee, so its prices cannot be typed here."
RATE_NEEDED = "Enter an hourly rate above 0."


class Refused(ValueError):
    """The figures or the choice cannot be saved (422)."""


def _latest(session: Session, proposal: Proposal):
    from app.services import document_service, proposal_writer_service as writer
    from app.schemas.proposal_writer import ProposalDraft

    draft = document_service.latest_proposal_draft(session, proposal.id)
    return writer._latest_writer_run(session, proposal.id), draft if isinstance(draft, ProposalDraft) else None


def typed_refused(session: Session, proposal: Proposal) -> str | None:
    from app.services.commercial import MARKETPLACE_RATE_MISSING, is_marketplace
    from app.services.proposal_writer_service import is_planning_run

    if proposal.proposal_template == "gov":
        return GOV
    if is_marketplace(proposal):
        return MARKETPLACE_RATE_MISSING
    if proposal.engine_offer_json:
        return OFFER
    return PLANNING if is_planning_run(_latest(session, proposal)[0]) else None


def _range_read(session: Session, proposal: Proposal) -> HoursRangeRead | None:
    found = figures.work(session, proposal)
    if found is None:
        return None
    stored, changed = figures.current(found, store.newest(session, proposal.id).get("ranges"))
    warning = None
    if stored is not None and figures.high_total(stored) < found.priced:
        warning = (f"The price covers {found.priced:,.1f} hours, above your high of {figures.high_total(stored):,.1f}. "
                   "Raise the high, or choose a smaller allowance.")
    rows = [] if stored is None else [HoursRowRead(key=key, low=row["low"], high=row["high"]) for key, row in stored["rows"].items()]
    return HoursRangeRead(expected=float(found.expected), priced=float(found.priced), hours_changed=changed, warning=warning,
                          parts=[HoursPartRead(key=p.key, name=p.name, expected=float(p.hours)) for p in found.parts],
                          kind=stored["kind"] if stored else None, rows=rows)


def read(session: Session, proposal: Proposal) -> EstimateRead:
    from app.services.commercial import draft_hides_prices, draft_types_prices, level_rates

    run, draft = _latest(session, proposal)
    typed = store.typed_at(proposal, session)
    if typed is not None:
        way, level, rate = "typed", typed, None
    else:
        level, rate = next(((name, rate) for name, rate in level_rates(session, proposal).items() if rate is not None), (None, None))
        way = None if rate is None else "hidden" if rate == 0 else "hourly"
    priced = draft is not None and not draft.engine_run_id and draft.pricing_model is not None and way is not None
    differs = priced and (draft_types_prices(draft) != (way == "typed")
                          or (way != "typed" and store.newest(session, proposal.id).get("mode") is not None
                              and draft_hides_prices(draft) != (way == "hidden")))
    return EstimateRead(way=way, level=level, rate=rate or None, typed_refused=typed_refused(session, proposal),
                        regenerate=bool(differs), hours=_range_read(session, proposal))


def choose(session: Session, proposal: Proposal, choice: PriceChoice) -> EstimateRead:
    """Saves the choice for this proposal. Typed prices reach the newest draft at once, written by code; by the hour and
    hidden follow with the next Regenerate Pricing, as a changed rate does."""
    from app.services import proposal_writer_service as writer
    from app.services.commercial import level_rates

    if choice.way == "typed":
        if reason := typed_refused(session, proposal):
            raise Refused(reason)
        proposal.billing_rate_override = None
    elif choice.way == "hidden":
        proposal.billing_rate_override = 0
    else:
        if choice.rate is not None:
            proposal.billing_rate_override = choice.rate
        elif not proposal.billing_rate_override:
            proposal.billing_rate_override = None
            if not next((rate for rate in level_rates(session, proposal).values() if rate is not None), None):
                session.rollback()
                raise Refused(RATE_NEEDED)
    before = store.newest(session, proposal.id)
    session.add(proposal)
    if choice.way != "typed" and before.get("mode") == "method":  # the estimate stays, at the rate just chosen
        rate = next((rate for rate in level_rates(session, proposal).values() if rate is not None), None)
        store.add(session, proposal, mode="method", ranges=before.get("ranges"), show_comparison=bool(before.get("show_comparison")),
                  parts=[{**part, "rate": None if rate is None else str(rate)} for part in before["parts"]])
    else:
        store.add(session, proposal, mode="typed" if choice.way == "typed" else "suggested", ranges=before.get("ranges"))
    run, draft = _latest(session, proposal)
    if choice.way == "typed" and run is not None and draft is not None:
        writer.use_priced_by_code(session, proposal, run, writer._writer_request_from_run(run))  # commits all of it
    else:
        session.commit()
    session.refresh(proposal)
    return read(session, proposal)


def save_range(session: Session, proposal: Proposal, update: HoursRangeUpdate) -> EstimateRead:
    """A new row that copies the choice before it, so it changes no price and no behaviour."""
    ranges = None
    if update.rows:
        found = figures.work(session, proposal)
        if found is None:
            raise Refused("This proposal has no hours to give a low and a high for.")
        rows = {row.key: (row.low, row.high) for row in update.rows}
        if wrong := figures.problems(found, update.kind, rows):
            raise Refused(" ".join(wrong))
        expected = {figures.WHOLE: found.expected} if update.kind == figures.WHOLE else {p.key: p.hours for p in found.parts}
        ranges = {"kind": update.kind, "rows": {key: {"low": str(low), "high": str(high), "expected": str(expected[key])}
                                                for key, (low, high) in rows.items()}}
    before = store.newest(session, proposal.id)
    store.add(session, proposal, mode=before.get("mode"), ranges=ranges, parts=before.get("parts"),
              show_comparison=bool(before.get("show_comparison")))
    session.commit()
    return read(session, proposal)
