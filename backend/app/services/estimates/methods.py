"""An estimate made with a method on one proposal: what it starts from, what it comes to, and its price in the draft.

A used estimate is a new "method_estimate" row that holds a full copy of the method, the items and the rate, so an
edited method or a changed rate never moves a price by itself; only a rate of 0, which hides prices, counts in the
next write. Every later write of the draft takes its hours and price from that row (pricing_model); the writer's own
figures are dropped."""

from decimal import Decimal
from math import ceil

from sqlmodel import Session

from app.models import Proposal
from app.schemas.estimation_method import EstimateItem, EstimationMethod, MethodLine
from app.schemas.estimates import EstimateFigures, MethodEstimateRead, MethodEstimateWrite
from app.services.engagement import weeks_text
from app.services.estimates import start, store
from app.services.estimates.calc import TYPED_HOURS, Missing, Result, calculate, line_price, own_rates

HOURLY = "t_and_m"
NO_RATE = "Enter an hourly rate first, or choose to hide prices."
PRICED_SIZES = "Sizes with a price of their own cannot fill the hours table. Add them as prices instead."
IN_THE_TABLE = "These hours are typed line by line. Change them in the Prices table."


def _line(key: str, name: str, value=None, **more) -> MethodLine:
    return MethodLine(key=key, name=name, value=value, **more)


# Only the 4 hours a point comes filled in (17-14 section 6); every other number is the firm's to type.
READY: list[EstimationMethod] = [
    EstimationMethod(key="story_points", name="Story points", based_on="story_points", source="starting",
                     lines=[_line("point", "Hours per point", 4)],
                     explanation="We size each piece of work in points and multiply by our hours per point."),
    EstimationMethod(key="tshirt", name="T-shirt sizes", based_on="tshirt",
                     lines=[_line("s", "S"), _line("m", "M"), _line("l", "L"),
                            _line("pm", "Project management", rule="of_rest")],
                     explanation="We give each deliverable a size, and each size has its hours."),
    EstimationMethod(key="stages", name="Hours by stage", based_on="stages",
                     lines=[_line(key, name) for key, name in (("discover", "Discover"), ("design", "Design"), ("build", "Build"),
                                                                ("test", "Test"), ("launch", "Launch"))],
                     explanation="We estimate the hours of each stage."),
    EstimationMethod(key="counted", name="Counted work", based_on="counted", lines=[_line("each", "Hours for each one")],
                     explanation="We count the things to be done and multiply by the hours each one takes."),
    EstimationMethod(key="fixed_time", name="Fixed time", based_on="fixed_time", lines=[_line("week", "Hours in a week")],
                     explanation="We set aside a fixed amount of time."),
]


def _parts(stored: dict) -> tuple[EstimationMethod, list[EstimateItem], Decimal | None] | None:
    if stored.get("mode") != "method" or not stored.get("parts"):
        return None
    part = stored["parts"][0]
    rate = part.get("rate")
    return (EstimationMethod.model_validate(part["method"]), [EstimateItem.model_validate(i) for i in part["items"]],
            None if rate is None else Decimal(rate))


def used(session: Session | None, proposal: Proposal | None):
    """The estimate this proposal's price comes from, or None."""
    return None if session is None or proposal is None else _parts(store.newest(session, proposal.id))


def _used_to_print(session: Session, proposal: Proposal):
    """The used estimate at its saved rate, or at 0 while the proposal, client or workspace hides prices."""
    from app.services.commercial import hides_prices_now

    found = used(session, proposal)
    if found is None or hides_prices_now(session, proposal) is None:
        return found
    return *found[:2], Decimal(0)


def _plan(session: Session, proposal: Proposal):
    """The proposal's plan with its tasks: (document, content), or (None, None)."""
    from app.services.planning_documents import service as planning

    for document in planning.list_documents(session, proposal.id):
        version = planning._current_version(document)
        content = version.content if version is not None else None
        if isinstance(content, dict) and isinstance(content.get("tasks"), list) and content["tasks"]:
            return document, content
    return None, None


def plan_items(content: dict | None) -> list[EstimateItem]:
    blocks = {task: block["title"] for block in (content or {}).get("delivery_blocks") or [] for task in block["task_ids"]}
    return [EstimateItem(key=task["id"], name=task["title"][:200], line="point", quantity=Decimal(str(task["story_points"])),
                         kind=task["primary_role"][:200], group=(blocks.get(task["id"]) or task["title"])[:200])
            for task in (content or {}).get("tasks") or []]


def _live_rate(session: Session, proposal: Proposal) -> Decimal | None:
    from app.services.commercial import level_rates

    rate = next((rate for rate in level_rates(session, proposal).values() if rate is not None), None)
    return None if rate is None else Decimal(str(rate))


def _side(side) -> EstimateFigures | None:
    return None if side is None else EstimateFigures(hours=side.hours, price=side.price, weeks=side.weeks, items=side.items)


def pricing_method_of(session: Session, proposal: Proposal) -> str:
    """How the proposal is priced (hourly, a fixed price), as the next saved price reads it."""
    from app.services import proposal_writer_service as writer

    run = writer._latest_writer_run(session, proposal.id)
    request = writer._writer_request_from_run(run) if run is not None else None
    return writer.effective_pricing_method(request, proposal, writer._proposal_campaigns(proposal))


def preview(method: EstimationMethod, items: list[EstimateItem], rate: Decimal | None, pricing_method: str = HOURLY) -> MethodEstimateRead:
    """What the numbers come to; saves nothing. Missing numbers are named. With AI, a fixed price is the price of the quote."""
    try:
        result = calculate(method, items, rate)
    except Missing as exc:
        return MethodEstimateRead(method=method, items=items, rate=rate, missing=exc.names)
    with_ai = _side(result.with_ai)
    if with_ai is not None:
        with_ai = with_ai.model_copy(update={"price": _offer(result, pricing_method)[1].price})
    return MethodEstimateRead(method=method, items=items, rate=rate, without_ai=_side(result.without_ai), with_ai=with_ai)


def read(session: Session, proposal: Proposal) -> MethodEstimateRead | None:
    """The used estimate, or for a planned proposal its tasks and points at the firm's hours a point; else None."""
    from app.services.settings_store import get_org_settings

    stored = store.newest(session, proposal.id)
    live = _live_rate(session, proposal)
    if (found := _parts(stored)) is not None:
        return preview(*found, pricing_method_of(session, proposal)).model_copy(update={"used": True, "live_rate": live, "show_comparison": bool(stored.get("show_comparison"))})
    document, content = _plan(session, proposal)
    if content is None:
        return None
    rates = {Decimal(str(task["hours_per_story_point"])) for task in content["tasks"]}
    each = rates.pop() if len(rates) == 1 else None
    base = start.of_plan(document)
    if base is None:
        own = [m for m in get_org_settings(session, proposal).estimation.methods if m.based_on == "story_points" and not m.archived]
        base = own[0] if own else READY[0]
    elif each is not None:
        base = base.model_copy(update={"lines": [base.lines[0].model_copy(update={"value": each}), *base.lines[1:]]})
    return preview(_with_run_allowance(session, proposal, base), plan_items(content), live, pricing_method_of(session, proposal)).model_copy(
        update={"live_rate": live, "from_plan": True, "plan_hours_per_point": None if each is None else float(each)})


def _with_run_allowance(session: Session, proposal: Proposal, method: EstimationMethod) -> EstimationMethod:
    """A price that came from a run keeps the allowance of that run, so changing a point moves only that point."""
    from app.services.engine_pricing import engine_offer_view
    from app.services.estimates import figures

    view = engine_offer_view(session, proposal) if proposal.engine_offer_json else None
    if view is None or view.own_method is not None:  # the run took its allowance from this very method
        return method
    work = figures._engine_work(view)
    percent = (work.priced / work.expected - 1) * 100 if work.expected else Decimal(0)
    return method.model_copy(update={"allowance_percent": max(percent, Decimal(0)).quantize(Decimal("0.01"))})


def _offer(result: Result, pricing_method: str):
    """(hours side, price side). On a fixed price working faster with AI does not lower the price."""
    hours = result.offer
    return hours, (result.without_ai or hours) if pricing_method != HOURLY else hours


def _total(side, members) -> Decimal:
    return sum((side.items.get(item.key, Decimal(0)) for item in members), Decimal(0))


def pricing_model(session: Session, proposal: Proposal, pricing_method: str):
    """The used estimate as the draft's cost model, every field set; None when the proposal uses no method."""
    from app.schemas.proposal_writer import PricingCostModel

    found = _used_to_print(session, proposal)
    if found is None:
        return None
    method, items, rate = found
    result = calculate(method, items, rate)
    hours, priced = _offer(result, pricing_method)
    groups: dict[str, list[EstimateItem]] = {}
    for item in items:
        groups.setdefault(item.group or item.name, []).append(item)
    rate = rate or Decimal(0)
    # Checking the AI's work is part of the work it speeds up, not a milestone of its own: the hours go to the milestone
    # where AI saves the most. The page's own estimate shows them apart.
    checked = max(groups, key=lambda name: _total(result.without_ai, groups[name]) - _total(hours, groups[name])) if "ai_check" in hours.items else None

    def total(side, name, members) -> Decimal:
        return _total(side, members) + (side.items.get("ai_check", Decimal(0)) if name == checked else 0)

    own = bool(rate) and own_rates(method, items)  # then every line is one item, and says its rate
    milestones = [{"milestone": name, "scope": ", ".join(item.name if item.scope is None else item.scope for item in members),
                   "notes": " ".join(item.notes for item in members if item.notes) or None, "hours": float(total(hours, name, members)),
                   "estimate": float(line_price(members[0], rate) if own else total(priced, name, members) * rate),
                   "rate": float(members[0].rate or rate) if own else None} for name, members in groups.items()]
    if not rate:  # what a line says of a price goes with the prices
        from app.schemas.proposal_writer import PricingMilestoneEstimate
        from app.services.proposal_writer_service import _without_milestone_prices

        milestones = [_without_milestone_prices(PricingMilestoneEstimate(**m), n) for n, m in enumerate(milestones, 1)]
    burn = method.hours_per_week * (priced.price / hours.hours if own else rate)
    return PricingCostModel(
        billing_rate=float(rate), recommended_weekly_hours=float(method.hours_per_week),
        weekly_burn=round(float(burn), 2) if own else float(burn), timeline_weeks=max(1, ceil(hours.hours / method.hours_per_week)),
        total_hours=float(hours.hours), total_budget=float(priced.price or 0), milestones=milestones, prices_hidden=not rate)


def writer_facts(session: Session | None, proposal: Proposal) -> str:
    """The hours of the used estimate for the writer, so no section names other ones. No price: the Pricing has it."""
    model = pricing_model(session, proposal, HOURLY) if used(session, proposal) is not None else None
    if model is None:
        return ""
    parts = "; ".join(f"{row.milestone}: {row.hours:g} hours" for row in model.milestones)
    return (f"\nThe size of this work is settled: {model.total_hours:g} hours in all, {weeks_text(model.timeline_weeks)} at "
            f"{model.recommended_weekly_hours:g} hours a week ({parts}). Where the text names hours or weeks of work, use these "
            "and no others.\n")


def comparison(session: Session, proposal: Proposal, pricing_method: str) -> str:
    """The job without and with AI, when a person ticked it. Two totals; never called a saving or a discount."""
    found = _used_to_print(session, proposal)
    if found is None or not store.newest(session, proposal.id).get("show_comparison"):
        return ""
    method, items, rate = found
    result = calculate(method, items, rate)
    if result.without_ai is None or result.with_ai is None:
        return ""
    before, after = result.without_ai, result.with_ai
    rows = [("Hours", f"{before.hours:,.1f}", f"{after.hours:,.1f}"), ("Time", weeks_text(before.weeks), weeks_text(after.weeks))]
    if rate:
        after_price = _offer(result, pricing_method)[1].price
        rows.append(("Price", f"${before.price:,.2f}", f"${after_price:,.2f}"))
    table = "\n".join(f"| {name} | {a} | {b} |" for name, a, b in rows)
    kinds = ", ".join(method.ai.kinds)
    return ("\n\n### Without and with AI\n\n| | Without AI | With AI (this proposal) |\n|---|---:|---:|\n" + table
            + f"\n\nThe speed-up is our own figure, applied to: {kinds}.")


def typed_hours(items: list[EstimateItem], hours_per_week: Decimal) -> MethodEstimateWrite:
    """The lines of the Prices table as an estimate: each line's hours as they were typed."""
    return MethodEstimateWrite(items=items, method=EstimationMethod(
        key=TYPED_HOURS, name="Your own hours", lines=[_line("hour", "Hours", 1)], hours_per_week=hours_per_week))


def paced_by_fee(model) -> bool:
    """A monthly fee for a number of months sets the pace of this draft: its hours are spread over those months."""
    return bool(model.monthly_fee and model.term_months and not model.prices_hidden
                and abs(model.recommended_weekly_hours - model.total_hours * 12 / 52 / model.term_months) < 0.0101)


def term_weeks(model) -> int:
    return ceil(model.term_months * 52 / 12)


def with_what_stays(model, before):
    """A draft's cost model with typed hours keeps what the lines do not say: the client's budget, the term, the months a
    fixed fee is paid in and the deferred items; and where no hours changed also each line's weeks and tasks, which belong
    to them. While prices are hidden, nothing that stays states one."""
    from app.services.price_text import without_prices
    from app.services.proposal_writer_service import _without_milestone_prices

    if before is None or before.prices_typed:
        return model
    kept = {name: getattr(before, name) for name in ("client_budget", "client_monthly_budget", "engagement_term", "deferred_items")}
    if before.monthly_fee and before.term_months and not model.prices_hidden:
        kept |= {"term_months": before.term_months, "monthly_fee": round(model.total_budget / before.term_months, 2)}
        if paced_by_fee(before):  # the client pays for these months, so the work takes them, however many hours it is
            kept["timeline_weeks"] = term_weeks(before)
    if [m.hours for m in model.milestones] == [m.hours for m in before.milestones]:
        kept["milestones"] = [now.model_copy(update={name: getattr(was, name) for name in ("start_week", "end_week", "blackout_safe", "tasks")})
                              for now, was in zip(model.milestones, before.milestones)]
        kept["timeline_weeks"] = before.timeline_weeks
        if model.prices_hidden:
            kept["milestones"] = [_without_milestone_prices(m, n) for n, m in enumerate(kept["milestones"], 1)]
    if model.prices_hidden:
        kept["deferred_items"] = [left for left in map(without_prices, before.deferred_items) if left]
    return model.model_copy(update=kept)


def types_hours(session: Session, proposal: Proposal) -> bool:
    found = used(session, proposal)
    return found is not None and found[0].key == TYPED_HOURS


def use(session: Session, proposal: Proposal, payload: MethodEstimateWrite, *, by_line: bool = False) -> None:
    """Saves the estimate and puts its hours and price into the newest draft. No model is asked. Nothing is committed
    before all of it is. `by_line`: the hours come from the Prices table."""
    from app.services import proposal_writer_service as writer
    from app.services.engine_runs.service import clear_offer
    from app.services.estimates.choice import GOV, PLANNING, Refused, _latest

    if payload.method.key == TYPED_HOURS and not by_line:
        raise Refused(IN_THE_TABLE)

    if proposal.proposal_template == "gov":
        raise Refused(GOV)
    run, draft = _latest(session, proposal)
    if writer.is_planning_run(run):
        raise Refused(PLANNING)
    if payload.method.gives == "price":
        raise Refused(PRICED_SIZES)
    rate = _live_rate(session, proposal)
    if rate is None:
        raise Refused(NO_RATE)
    try:
        calculate(payload.method, payload.items, rate)
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    _save_points(session, proposal, payload)
    if proposal.engine_offer_json:
        clear_offer(session, proposal.id, commit=False)
    part = {"key": "project", "method": payload.method.model_dump(mode="json"),
            "items": [item.model_dump(mode="json") for item in payload.items], "rate": str(rate)}
    store.add(session, proposal, mode="method", ranges=store.newest(session, proposal.id).get("ranges"), parts=[part],
              show_comparison=payload.show_comparison)
    if run is not None and draft is not None:
        writer.use_priced_by_code(session, proposal, run, writer._writer_request_from_run(run))  # commits all of it
    else:
        session.commit()


def _save_points(session: Session, proposal: Proposal, payload: MethodEstimateWrite) -> None:
    """The plan's documents show the same points as the price: a changed plan is saved as its next version."""
    from app.services.estimates.choice import Refused
    from app.services.planning_documents import service as planning
    from app.services.planning_documents.repair import _derive_block_totals
    from app.services.planning_documents.schemas import JiraPlan

    document, content = _plan(session, proposal)
    points = {item.key: item.quantity for item in payload.items}
    if content is None or payload.method.based_on != "story_points" or set(points) != {task["id"] for task in content["tasks"]}:
        return
    each = payload.method.lines[0].value
    changed = False
    for task in content["tasks"]:
        if Decimal(str(task["story_points"])) != points[task["id"]] or Decimal(str(task["hours_per_story_point"])) != each:
            task["story_points"], task["hours_per_story_point"] = format(points[task["id"]], "f"), format(each, "f")
            changed = True
    if not changed:
        return
    _derive_block_totals(content)
    try:
        JiraPlan.model_validate(content)
    except ValueError as exc:
        raise Refused("The plan cannot take these points. Every task needs more than 0 points.") from exc
    planning.edit_document(session, proposal.id, document.id, content)
    planning.review_document(session, proposal.id, document.id)


def stop(session: Session, proposal: Proposal) -> None:
    """Back to the workspace's own way. Typed prices reach the draft at once, and so do the hours and price from before the
    method. Where something else was written since, they stay until the next Regenerate Pricing."""
    from app.services import proposal_writer_service as writer
    from app.services.estimates.choice import _kept, _latest

    if store.can_type_prices(proposal) and store.workspace_types_prices(session, proposal):
        proposal.billing_rate_override = None  # it was there for the estimate only
        session.add(proposal)
    store.add(session, proposal, mode=None, ranges=None, back=True)
    run, draft = _latest(session, proposal)
    typed = store.types_prices(proposal, session)
    kept = None if typed else _kept(session, proposal, (writer.METHOD_BY_CODE,))
    if (typed or kept is not None) and run is not None and draft is not None:
        writer.use_priced_by_code(session, proposal, run, writer._writer_request_from_run(run), kept=kept)  # commits all of it
    else:
        session.commit()
    session.refresh(proposal)
