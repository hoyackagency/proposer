"""The Prices table of a proposal: the lines with hours and the added items, read as one and saved as one.

The hours stay where every document reads them. A change of a line with hours is an estimate of its own ("method_estimate",
app.services.estimates.methods, the method that holds typed hours), and code writes the draft's Pricing from it: no model
is asked, and the quote, the Pricing text, the page at a glance, the weeks and the files agree. The items are the stored
quote lines. A save commits once, so the whole table is saved or nothing is."""

import hashlib
import json
from datetime import datetime, timezone
from decimal import ROUND_UP, Decimal
from uuid import UUID

from sqlmodel import Session

from app.models import Proposal
from app.models.quote import QuoteLine
from app.schemas.estimates import MethodEstimateWrite
from app.schemas.estimation_method import EstimateItem
from app.schemas.price_table import HourLineRead, HourLineWrite, PriceItemRead, PriceItemWrite, PriceTableRead, PriceTableWrite
from app.schemas.quote import QuoteLineCreate, check_kind_billing
from app.services import catalog, quote, quote_view
from app.services.engagement import own_rates, rate_shown, weeks_named
from app.services.engine_pricing import ConflictError, engine_offer_view, offer_applies
from app.services.estimates import methods, store
from app.services.estimates.choice import BUSY, PLANNING, Refused
from app.services.last_change import touch
from app.services.quote_quantity import check_quantity, saved

CHANGED = "The prices changed since you opened them. Load them again, then make your changes."
TYPED = "You type the prices of this proposal, so it has no lines with hours."
NO_RATE = "Enter an hourly rate first, or choose to type the prices."
AI_PRICE = ("The price of these hours comes from an estimate where AI makes the work faster and the price stays the same. "
            "Change it under Estimate method.")
LAST_LINE = "Keep at least one line with hours. If your price has no hours, choose “I type the prices” under How prices are set."
NO_HOURS = "Give at least one line some hours."
_KIND = {"one_time": "one_time_fee", "usage": "usage"}


def _model(session: Session, proposal: Proposal, draft):
    """The cost model the lines come from: the draft's, or before there is a draft the one of the estimate in use."""
    if draft is not None:
        return draft.pricing_model
    return methods.pricing_model(session, proposal, methods.pricing_method_of(session, proposal))


def _refused(session: Session, proposal: Proposal, model, automatic: bool, rate: Decimal | None) -> str | None:
    from app.services.proposal_writer_service import _latest_writer_run, is_planning_run

    if store.types_prices(proposal, session):
        return TYPED
    if is_planning_run(_latest_writer_run(session, proposal.id)):
        return PLANNING
    found = methods.used(session, proposal)
    faster = (found is not None and found[0].ai is not None and not found[0].ai.included
              and methods.pricing_method_of(session, proposal) != methods.HOURLY)
    if faster or (model is not None and not automatic and not own_rates(model) and not rate_shown(model)):
        return AI_PRICE
    return NO_RATE if rate is None else None


def _replaces(session: Session, proposal: Proposal, automatic: bool) -> str | None:
    found = methods.used(session, proposal)
    if automatic:
        source = "the automatic price"
    elif found is not None and not methods.types_hours(session, proposal):
        source = f"the estimate “{found[0].name}”"
    else:
        return None
    plan = " The planning documents keep the hours they have." if methods._plan(session, proposal)[1] is not None else ""
    return f"These hours come from {source}. If you change them, your own hours count instead.{plan}"


def _rate_was_chosen(session: Session, proposal: Proposal, live: Decimal | None) -> bool:
    """Whether a person chose the rate that counts now for this proposal: one of its own, or the usual one again after the
    draft was written. Else the draft keeps its rate, which the brief can have named."""
    from app.services.proposal_writer_service import _latest_writer_run

    if proposal.billing_rate_override:
        return True
    if (found := methods.used(session, proposal)) is not None:
        return found[2] == live  # an estimate has the rate that was chosen last
    run = _latest_writer_run(session, proposal.id)
    return bool(run is not None and store.newest(session, proposal.id).get("back")
                and not store.newest(session, proposal.id, run.created_at).get("back"))


def _hour_items(session: Session, proposal: Proposal, model) -> list[EstimateItem]:
    """The lines with hours as they are now, with the words and the rates they have."""
    if methods.types_hours(session, proposal):
        return methods.used(session, proposal)[1]
    return [EstimateItem(key=f"m{n}", name=m.milestone.strip()[:200] or f"Line {n}", line="hour", quantity=round(Decimal(str(m.hours)), 2),
                         scope="" if m.scope == m.milestone else m.scope[:4000], notes=(m.notes or "")[:2000] or None)
            for n, m in enumerate(model.milestones if model is not None else [], 1)]


def busy(session: Session, proposal: Proposal) -> str | None:
    from app.services import write_jobs
    from app.services.adversarial.service import answers_running

    # The automatic review does not hold the prices (17-54): only a draft that is being written does.
    running = answers_running(session, proposal.id) or write_jobs.job_active(session, proposal.id) or write_jobs.writer_running(session, proposal.id)
    return BUSY if running else None


def _read(session: Session, proposal: Proposal):
    """(the table, the cost model of its hours, its lines with hours)."""
    from app.services.proposal_writer_service import pricing_changed_by_hand

    draft = quote_view.bound_latest_draft(session, proposal)
    typed = store.types_prices(proposal, session)
    model = None if typed else _model(session, proposal, draft)
    automatic = draft is not None and offer_applies(session, proposal, draft) and engine_offer_view(session, proposal) is not None
    live = methods._live_rate(session, proposal)
    lines = _hour_items(session, proposal, model) if model is not None else []
    shown = model is not None and not model.prices_hidden
    refused = _refused(session, proposal, model, automatic, live)
    rate, old_rate = live, None
    if live and shown and model.billing_rate:
        rate = Decimal(str(model.billing_rate))
        if rate != live and not automatic and refused is None and _rate_was_chosen(session, proposal, live):
            # The rate a person chose is the one the next save uses; the draft has the older one until then.
            rate, old_rate = live, rate if any(item.rate is None for item in lines) else None
    if automatic and lines and rate:
        lines, rate = _with_one_rate(_at_their_price(lines, model), rate)
    amounts = ([m.estimate for m in model.milestones] if shown and old_rate is None and len(model.milestones) == len(lines)
               else [None] * len(lines))
    table = PriceTableRead(
        version="", way="typed" if typed else "hidden" if live == 0 else "hourly", rate=float(rate) if rate else None,
        hours=[HourLineRead(key=item.key, name=item.name, scope=item.scope or "", hours=float(item.quantity),
                            rate=None if item.rate is None else float(item.rate), amount=amount) for item, amount in zip(lines, amounts)],
        old_rate=None if old_rate is None else float(old_rate),
        hours_refused=refused, replaces=_replaces(session, proposal, automatic) if lines else None,
        text_by_hand=draft is not None and pricing_changed_by_hand(session, proposal.id),
        weeks=weeks_named(model) if lines else None,
        items=[PriceItemRead(id=line.id, name=view.name, quantity=float(view.quantity), unit=view.unit, unit_price=float(view.unit_price),
                             billing=view.billing, kind=view.kind, amount=float(view.amount), optional=view.optional, free=view.offer is not None,
                             check_quantity=check_quantity(view))
               for line, view in zip(proposal.quote_lines, quote.stored_lines(proposal, quote.effective_terms(proposal, draft)))],
        busy=busy(session, proposal), terms=quote.effective_terms(proposal, draft), terms_said=quote.terms_said(proposal, draft))
    # Terms have a form of their own too, and saving that one takes nothing away from what is typed in the table.
    text = json.dumps(table.model_dump(mode="json", exclude={"version", "busy", "text_by_hand", "terms", "terms_said"}), sort_keys=True)
    return table.model_copy(update={"version": hashlib.sha256(text.encode()).hexdigest()}), model, lines


def read(session: Session, proposal: Proposal) -> PriceTableRead:
    quote_view.require_standard(proposal)
    return _read(session, proposal)[0]


def _new_lines(now: list[EstimateItem], wanted: list[HourLineWrite]) -> list[EstimateItem]:
    held, taken = {item.key: item for item in now}, {item.key for item in now}
    names: set[str] = set()
    out = []
    for line in wanted:
        if line.name.casefold() in names:
            raise Refused(f"Two lines are named {line.name}. Give each line its own name.")
        names.add(line.name.casefold())
        was = held.pop(line.key, None) if line.key is not None else None
        key = was.key if was is not None else next(k for n in range(1, len(wanted) + len(taken) + 2) if (k := f"line_{n}") not in taken)
        taken.add(key)
        out.append(EstimateItem(key=key, name=line.name, line="hour", quantity=line.hours, rate=line.rate, notes=was.notes if was else None,
                                scope=line.scope if line.scope is not None else (was.scope or "") if was else ""))
    return out


def _at_their_price(items: list[EstimateItem], model) -> list[EstimateItem]:
    """The lines of an automatic price with the rate that makes each one's price, which holds more than its hours at the
    rate: a line that nobody changes then keeps its price when another one is changed."""
    return [item.model_copy(update={"rate": round(Decimal(str(m.estimate)) / item.quantity, 2)}) if item.quantity and m.estimate else item
            for item, m in zip(items, model.milestones)]


def _with_one_rate(items: list[EstimateItem], rate: Decimal | None) -> tuple[list[EstimateItem], Decimal | None]:
    """(the lines, the rate of the proposal). A line has a rate only where it differs; where all have the same one, that is
    the proposal's rate, and the documents can state it."""
    if rate is None:  # prices are hidden: the lines keep the rates they had for when prices show again
        return items, None
    each = {item.rate or rate for item in items}
    if len(each) == 1:
        rate = each.pop()
    return [item.model_copy(update={"rate": None if (item.rate or rate) == rate else item.rate}) for item in items], rate


def _said(items: list[EstimateItem]) -> list[tuple]:
    return [(item.name, item.scope or "", item.quantity, item.rate) for item in items]


def _pace(session: Session, proposal: Proposal, model, hours: Decimal) -> Decimal:
    """The hours a week that give the lines the weeks they have now, so more hours take more weeks at the same pace. A
    monthly fee for a number of months keeps its months, so more hours are more hours a week."""
    from app.services.settings_store import get_org_settings

    if model is not None and methods.paced_by_fee(model):
        return max((hours / methods.term_weeks(model)).quantize(Decimal("0.01"), ROUND_UP), Decimal("0.01"))
    found = methods.used(session, proposal)
    if found is not None and not proposal.engine_offer_json:
        return found[0].hours_per_week
    if model is None or not model.total_hours:
        return Decimal(str(get_org_settings(session, proposal).commercial.weekly_pace_hours))
    pace = Decimal(str(model.total_hours)) / weeks_named(model)
    return min(max(pace.quantize(Decimal("0.01"), ROUND_UP), Decimal("0.01")), Decimal(1000))


def locked(session: Session, proposal_id: UUID) -> Proposal:
    """The proposal as it is now, held until the save ends: one save at a time. The lock of its drafts comes first, as it
    does where a draft is saved, so two saves never wait for each other."""
    from app.services.proposal_writer_service import lock_proposal_drafts

    lock_proposal_drafts(session, proposal_id)
    proposal = session.get(Proposal, proposal_id, with_for_update=True, populate_existing=True)
    session.expire(proposal, ["quote_lines"])
    return proposal


def save(session: Session, proposal: Proposal, payload: PriceTableWrite) -> PriceTableRead:
    """The whole table, or nothing: whatever is refused leaves the session uncommitted, and the route rolls it back."""
    quote_view.require_standard(proposal)
    now, model, lines = _read(session, proposal)
    if payload.version != now.version:
        raise ConflictError(CHANGED)
    if now.busy:
        raise ConflictError(now.busy)
    wanted = _new_lines(lines, payload.hours)
    before = None if now.rate is None else Decimal(str(now.rate))
    wanted, rate = _with_one_rate(wanted, before)
    edited = _said(wanted) != _said(lines) or rate != before
    changed = edited or now.old_rate is not None  # any save brings the draft to the rate the table shows
    if changed and now.hours_refused:
        raise Refused(now.hours_refused)
    if changed and not wanted:
        raise Refused(LAST_LINE)
    if changed and not sum(item.quantity for item in wanted):
        raise Refused(NO_HOURS)
    _save_items(session, proposal, payload.items)
    if payload.terms is not None:
        proposal.quote_terms_json = payload.terms.model_dump_json()
    touch(session, proposal)
    if changed and rate is not None and rate != methods._live_rate(session, proposal):
        proposal.billing_rate_override = float(rate)  # the rate this proposal has, wherever it is read
    session.flush()
    if changed:
        found = methods.used(session, proposal)
        if edited or found is None:
            estimate = methods.typed_hours(wanted, _pace(session, proposal, model, sum((item.quantity for item in wanted), Decimal(0))))
        else:  # only the rate is new, so the estimate in use stays
            estimate = MethodEstimateWrite(method=found[0], items=found[1], show_comparison=bool(store.newest(session, proposal.id).get("show_comparison")))
        methods.use(session, proposal, estimate, by_line=True)  # commits all of it
    else:
        session.commit()
    session.refresh(proposal)
    return _read(session, proposal)[0]


def _save_items(session: Session, proposal: Proposal, wanted: list[PriceItemWrite]) -> None:
    from app.services.offers import drop_loose_end_date

    held = {line.id: line for line in proposal.quote_lines}
    ids = [item.id for item in wanted if item.id is not None]
    if len(set(ids)) != len(ids) or set(ids) - set(held):
        raise ConflictError(CHANGED)
    for position, item in enumerate(wanted):
        if item.id is None:
            session.add(_new_item(session, proposal, item, position))
        else:
            _change_item(held[item.id], item, position)
            session.add(held[item.id])
    removed = [line for key, line in held.items() if key not in set(ids)]
    for line in removed:
        session.delete(line)
    session.flush()
    session.expire(proposal, ["quote_lines"])
    if any(line.offer is not None for line in removed):
        drop_loose_end_date(proposal)
        session.add(proposal)


def _new_item(session: Session, proposal: Proposal, item: PriceItemWrite, position: int) -> QuoteLine:
    kind = _KIND.get(item.billing, "recurring_service")
    if item.item_id is not None:  # one of the price list keeps its kind where it can be billed so
        own = catalog.get_item(session, item.item_id).kind
        try:
            check_kind_billing(own, item.billing)
            kind = own
        except ValueError:
            pass
    return quote_view.new_line(session, proposal, QuoteLineCreate(
        item_id=item.item_id, name=item.name, kind=kind, unit=item.unit or "each", billing=item.billing, quantity=float(item.quantity),
        unit_price=float(item.unit_price), scope_ref=item.name), position)


def _change_item(line: QuoteLine, item: PriceItemWrite, position: int) -> None:
    before = (line.name, line.quantity, line.unit, line.unit_price, line.billing, line.position, line.quantity_basis)
    if line.offer is not None and item.billing == "usage":
        raise Refused(f"{line.name} is free. Take that off first, then bill it by use.")
    if line.billing != item.billing:
        try:
            check_kind_billing(line.kind, item.billing)
        except ValueError:
            line.kind = _KIND.get(item.billing, "recurring_service")
        line.billing = item.billing
    if line.scope_ref == line.name:
        line.scope_ref = item.name
    quantity = catalog._quantity(item.quantity)
    if item.quantity_ok or quantity != line.quantity:
        line.quantity_basis = saved(line.quantity_basis)
    line.name, line.quantity, line.unit, line.unit_price, line.position = item.name, quantity, item.unit or "each", catalog._money(item.unit_price), position
    if before != (line.name, line.quantity, line.unit, line.unit_price, line.billing, line.position, line.quantity_basis):
        line.updated_at = datetime.now(timezone.utc)
