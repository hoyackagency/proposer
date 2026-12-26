"""Reads and saves how a proposal's prices are made, and its low and high (app.services.estimates.store holds the rows)."""

import json
from datetime import date, timedelta
from uuid import UUID

from sqlmodel import Session

from app.models import Proposal
from app.schemas.invoice_days import InvoiceDays
from app.schemas.estimates import (
    EstimateRead, HoursPartRead, HoursRangeRead, HoursRangeUpdate, HoursRowRead, PriceChoice,
)
from app.services.estimates import figures, store
from app.services.offers import SENT_LOCK, is_draft

BUSY = "This proposal is being written. Change its prices when that is done, in a few minutes."
GOV = "Formal bids price each item you list. Estimating methods are not used here."
OFFER = "This proposal uses a price from an estimate. Clear that price first, then type your own."
PLANNING = "A planning engagement has its own fee, so its prices cannot be typed here."
RATE_NEEDED = "Enter an hourly rate above 0."
NO_WAY_BACK = "Your workspace has no hourly rate to go back to. Enter one here, or add it in Settings."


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


def start_refused(session: Session, proposal: Proposal) -> str | None:
    """Why no start date can be typed on this proposal, or None. An estimate with a date of its own keeps it."""
    from app.services.engine_pricing import offer_status, plan_dated
    from app.services.proposal_writer_service import is_planning_run

    if not is_draft(proposal):
        return SENT_LOCK
    view = offer_status(session, proposal)[0]
    if view is not None:
        return None if plan_dated(view) else "This estimate already has a start date of its own."
    if proposal.proposal_template == "gov":
        return "A formal bid without an automatic price takes its dates from the request."
    return PLANNING if is_planning_run(_latest(session, proposal)[0]) else None


def save_start_date(session: Session, proposal: Proposal, day: date | None) -> EstimateRead:
    """Every page and graph reads the day when it is made, so nothing has to be written again."""
    from app.services.commercial import workspace_today

    if reason := start_refused(session, proposal):
        raise Refused(reason)
    today = workspace_today(session, proposal)
    if day is not None and not today <= day <= today + timedelta(days=5 * 366):
        raise Refused("Choose today or a later day, within five years.")
    if day != store.start_date(session, proposal):
        store.set_start_date(session, proposal, day)
        session.commit()
        session.refresh(proposal)
    return read(session, proposal)


def save_invoice_days(session: Session, proposal: Proposal, days: InvoiceDays) -> EstimateRead:
    """A person's choice of when this proposal's monthly invoices go out. Nothing has to be written again."""
    from app.services import defaults_snapshot

    # The row as it is stored now, locked until the commit: a proposal that was marked sent meanwhile is refused, and a
    # choice or a redraft saved at the same moment is not written over (shows.save does the same).
    locked = defaults_snapshot._locked(session, proposal.id)
    if locked is None or not is_draft(locked):
        session.rollback()
        raise Refused(SENT_LOCK)
    if days != defaults_snapshot.invoice_days(locked):
        defaults_snapshot.set_invoice_days(session, locked, days)
        session.commit()
        session.refresh(locked)
    else:
        session.rollback()  # nothing to write: give the lock back
    return read(session, locked)


def _invoices(session: Session, proposal: Proposal, draft) -> tuple[list[str], str | None]:
    """(the invoices this proposal's choice gives with its typed start date, one line each; the rule in words). No lines
    without a start date, without monthly invoices, or where the price comes from an estimate with dates of its own."""
    from app.services import defaults_snapshot, engagement
    from app.services.company_profile import get_profile

    days = defaults_snapshot.invoice_days(proposal)
    if days is None or draft is None or draft.pricing_model is None or draft.engine_run_id or proposal.engine_offer_json:
        return [], days.words() if days else None
    try:
        terms = engagement.resolve_schedule_terms(proposal, get_profile(session, proposal.organization_id), draft)
        schedule = engagement.from_pricing_model(draft.pricing_model, terms)
    except ValueError:
        schedule = None
    start = store.start_date(session, proposal)
    if schedule is None or engagement.with_invoice_rule(schedule, days).invoice_rule is None:
        return [], days.words()
    rule = engagement.with_invoice_rule(schedule, days).invoice_rule
    if start is None:
        return [], rule
    invoices = engagement.dated(schedule, start, days).invoices
    lines = [engagement.next_invoice_words(invoice) for invoice in invoices]
    # How a part month is charged is named once, on the first invoice with days of its own, and only where it is not the default.
    by = days.fee_by if schedule.terms.type == "monthly_fee" else days.time_by
    first = next((n for n, invoice in enumerate(invoices) if invoice.first_day is not None), None)
    if by and first is not None:
        lines[first] += f", by {by.replace('_', ' ')}"
    return lines, rule


def way_of(session: Session, proposal: Proposal) -> tuple[str | None, str | None, float | None]:
    """(how the prices of the proposal are made, the level that says so, the rate). None: nobody has said it."""
    from app.services.commercial import level_rates

    if (typed := store.typed_at(proposal, session)) is not None:
        return "typed", typed, None
    level, rate = next(((name, rate) for name, rate in level_rates(session, proposal).items() if rate is not None), (None, None))
    return (None if rate is None else "hidden" if rate == 0 else "hourly"), level, rate


def read(session: Session, proposal: Proposal) -> EstimateRead:
    from app.services.commercial import draft_hides_prices, draft_types_prices

    run, draft = _latest(session, proposal)
    stored = store.newest(session, proposal.id)
    way, level, rate = way_of(session, proposal)
    priced = draft is not None and not draft.engine_run_id and draft.pricing_model is not None and way is not None
    differs = priced and (draft_types_prices(draft) != (way == "typed")
                          or (way != "typed" and (stored.get("mode") is not None or stored.get("back"))
                              and draft_hides_prices(draft) != (way == "hidden")))
    from app.services import defaults_snapshot

    next_invoices, invoice_rule = _invoices(session, proposal, draft)
    return EstimateRead(invoice_days=defaults_snapshot.invoice_days(proposal), next_invoices=next_invoices, invoice_rule=invoice_rule,
                        invoice_days_refused=None if is_draft(proposal) else SENT_LOCK,
                        way=way, level=level, rate=rate or None, workspace_way=_workspace_way(session, proposal),
                        own=stored.get("mode") in ("typed", "suggested") or proposal.billing_rate_override is not None, typed_refused=typed_refused(session, proposal),
                        regenerate=bool(differs), hours=_range_read(session, proposal),
                        start_date=store.start_date(session, proposal), start_refused=start_refused(session, proposal))


def _workspace_way(session: Session, proposal: Proposal) -> str | None:
    """How this proposal's prices are made without an answer of its own; None where no rate is saved for it."""
    from app.services.commercial import level_rates

    if store.can_type_prices(proposal) and store.workspace_types_prices(session, proposal):
        return "typed"
    rate = next((rate for level, rate in level_rates(session, proposal).items() if level != "proposal" and rate is not None), None)
    return None if rate is None else "hidden" if rate == 0 else "hourly"


def _kept(session: Session, proposal: Proposal, also: tuple[str, ...] = ()):
    """The hours and price from before the prices were typed, where nothing else was written since and the rate and the
    way of charging are the same: going back then asks no model, so no hour and no milestone changes.
    `also`: other ways the code wrote the Pricing that are passed over too, such as a method somebody stopped using."""
    from app.models import AgentRun
    from app.schemas.proposal_writer import ProposalDraft
    from app.services import proposal_writer_service as writer
    from app.services.commercial import level_rates

    newest = run = writer._latest_writer_run(session, proposal.id)
    while run is not None and run.model_used in (writer.TYPED_BY_CODE, *also):
        before = json.loads(run.input_json or "{}").get("regenerated_from_run_id")
        run = session.get(AgentRun, UUID(before)) if before else None
    if run is None or run is newest:
        return None
    if also and store.newest(session, proposal.id, run.created_at).get("mode") == "method":
        return None  # the text was written while the method was in use: its price is an earlier one of the method
    model = ProposalDraft.model_validate_json(run.output_json).pricing_model
    rate = next((rate for rate in level_rates(session, proposal).values() if rate is not None), None)
    method = writer.effective_pricing_method(writer._writer_request_from_run(newest), proposal, writer._proposal_campaigns(proposal))
    same = model is not None and not model.prices_typed and rate is not None and model.pricing_method == method
    return model if same and model.prices_hidden == (rate == 0) and abs(model.billing_rate - rate) < 0.005 else None


def choose(session: Session, proposal: Proposal, choice: PriceChoice) -> EstimateRead:
    """Saves the choice for this proposal. Typed prices reach the newest draft at once, written by code, and so do the
    hours and price from before them. Else by the hour and hidden follow with the next Regenerate Pricing, as a changed
    rate does."""
    from app.services import proposal_writer_service as writer
    from app.services.commercial import level_rates

    if choice.way == "typed":
        if reason := typed_refused(session, proposal):
            raise Refused(reason)
        proposal.billing_rate_override = None
    elif choice.way == "hidden":
        proposal.billing_rate_override = 0
    elif choice.way == "workspace":
        proposal.billing_rate_override = None
        if _workspace_way(session, proposal) is None:
            session.rollback()
            raise Refused(NO_WAY_BACK)
        if _workspace_way(session, proposal) == "typed" and (reason := typed_refused(session, proposal)):
            session.rollback()
            raise Refused(reason)
    else:
        if choice.rate is not None:
            proposal.billing_rate_override = choice.rate
        elif not proposal.billing_rate_override:
            proposal.billing_rate_override = None
            if not next((rate for rate in level_rates(session, proposal).values() if rate is not None), None):
                session.rollback()
                raise Refused(RATE_NEEDED)
    before = store.newest(session, proposal.id)
    typed = choice.way == "typed" or choice.way == "workspace" and _workspace_way(session, proposal) == "typed"
    session.add(proposal)
    if not typed and before.get("mode") == "method":  # the estimate stays, at the rate just chosen
        rate = next((rate for rate in level_rates(session, proposal).values() if rate is not None), None)
        store.add(session, proposal, mode="method", ranges=before.get("ranges"), show_comparison=bool(before.get("show_comparison")),
                  parts=[{**part, "rate": None if rate is None else str(rate)} for part in before["parts"]])
    else:
        mode = None if choice.way == "workspace" else "typed" if typed else "suggested"
        store.add(session, proposal, mode=mode, ranges=before.get("ranges"), back=mode is None)
    run, draft = _latest(session, proposal)
    kept = None if typed or before.get("mode") == "method" else _kept(session, proposal)
    if (typed or kept is not None) and run is not None and draft is not None:
        writer.use_priced_by_code(session, proposal, run, writer._writer_request_from_run(run), kept=kept)  # commits all of it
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
    store.add(session, proposal, mode=before.get("mode"), ranges=ranges, parts=before.get("parts"), back=bool(before.get("back")),
              show_comparison=bool(before.get("show_comparison")))
    session.commit()
    return read(session, proposal)
