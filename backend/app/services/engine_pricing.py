"""The adopted engine run and offer as the single source of a proposal's client-facing prices (WS3c)."""

import json
import logging
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.core import auth
from app.models.engine_run import EngineRun
from app.schemas.quote import HoursAllowance
from app.services.engine_runs.calendar import end_date, working_weeks
from app.services.engine_runs.service import current_commercial


class OfferView(BaseModel):
    run_id: str
    row: dict
    milestones: list[dict]
    hours: dict[str, str]
    priced_percentile: int = 70
    phase3: bool = False
    start_date: str
    target_date: str | None = None
    uses_premium: bool = False
    alternatives: list[dict] = []
    milestone_dates: list[dict] = []
    target: dict | None = None  # WS6: {"date", "verdict", "chain_end"} when the run has a target date
    approved_rate: str | None = Field(default=None, exclude_if=lambda value: value is None)  # set: every row is hours x this rate
    bidding_methodology: Literal["story_points"] | None = Field(default=None, exclude_if=lambda value: value is None)
    delivery_blocks: list[dict] | None = Field(default=None, exclude_if=lambda value: value is None)
    simulated: bool = Field(default=False, exclude_if=lambda value: not value)  # the hours come from a settled simulation
    ai_work: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)  # the work it counts on AI for
    firm: bool = Field(default=False, exclude_if=lambda value: not value)  # a client workspace's offer
    # Set for a proposal with the new graphs (17-15): its plan's start date is the day the plan was made, so weeks print;
    # and a firm's story points print without the hours behind them.
    weeks_only: bool = Field(default=False, exclude_if=lambda value: not value)
    points_only: bool = Field(default=False, exclude_if=lambda value: not value)
    own_method: str | None = Field(default=None, exclude_if=lambda value: value is None)  # made with the firm's own method: its name
    hidden_notes: list[str] = Field(default=[], exclude_if=lambda value: not value)  # the method notes a person took out


class ConflictError(ValueError):
    """A request the current state refuses (HTTP 409 at the routes)."""


PRICING_FROM_OFFER = "pricing comes from the engine offer; change the offer instead"


def refuse_pricing_edit(session, proposal, draft) -> None:
    """Pricing edits cannot take effect on an engine-priced draft: the offer renders the price (WS3c follow-up)."""
    if proposal is not None and offer_applies(session, proposal, draft) and engine_offer_view(session, proposal) is not None:
        raise ConflictError(PRICING_FROM_OFFER)


def _priced(rate: str | None) -> str:
    return f"at ${float(rate):,g} an hour" if rate is not None else "without your hourly rate"


def _typed_rate_reason(typed: float | None, priced_at: str | None, *, bid: bool = False) -> str | None:
    """Why a firm's offer is out of date because of the hourly rate, or None. A formal bid (`bid`) needs its price
    schedule, so at 0 its way out is another one.

    Only a rate typed on the proposal counts, a typed 0 included. The client's or the workspace's rate may change after an
    offer is made, and an offer made before firms were priced at their own rate has none: both stay as they were priced."""
    if typed is None or (priced_at is not None and Decimal(str(typed)) == Decimal(priced_at)):
        return None
    again = "run the estimate again and choose its new price"
    if typed == 0:
        way_out = (f"enter an hourly rate, {again}, or clear the offer and give each price item an amount" if bid else
                   f"clear the offer and regenerate Pricing, or enter an hourly rate, {again}")
        return (f"this price was worked out {_priced(priced_at)}, and the rate on this proposal is now 0, which means prices "
                f"are not shown; {way_out}")
    return f"this price was worked out {_priced(priced_at)}, and the rate on this proposal is now ${typed:,g} an hour; {again}"


def refuse_ignored_rate(session, proposal, sent: float | None) -> None:
    """A client workspace's write that sends an hourly rate to a proposal its offer prices at another one: the offer's price
    would win and the rate would be dropped in silence, so the write is refused and says so. A 0 goes on, since the price of
    a chosen offer is never hidden; without a usable offer the writer prices the draft at the rate sent."""
    if not sent or auth.is_internal(proposal.organization_id) or (view := engine_offer_view(session, proposal)) is None:
        return
    if view.approved_rate is not None and Decimal(str(sent)) == Decimal(view.approved_rate):
        return
    raise ConflictError(
        f"This proposal takes its price from its offer, which was worked out {_priced(view.approved_rate)}, so the ${sent:,g} an "
        f"hour sent with this write would change nothing. Leave the rate out to keep the offer's price, or clear the offer to "
        f"use ${sent:,g}.")


def offer_status(session, proposal) -> tuple[OfferView | None, str | None]:
    """(view, None) for a usable offer; (None, reason) for a stale one; (None, None) when there is no offer."""
    offer = proposal.engine_offer
    if not offer:
        return None, None
    if proposal.proposal_template == "gov" and (proposal.bid_context or {}).get("price_items"):
        return None, "explicit price items conflict with the engine offer; remove the price items or clear the offer"
    try:
        run = session.get(EngineRun, UUID(str(offer.get("run_id"))))
    except ValueError:
        run = None
    if run is None or run.proposal_id != proposal.id:
        return None, "the offered engine run no longer exists"
    if not run.adopted:
        return None, "the offered engine run is no longer the adopted run"
    from app.services.estimation_evidence.replay import verify_run

    if verify_run(run).status == "altered":
        return None, "the offered engine run's payload was altered; re-run the engines"
    client = run.outputs.get("client") or {}
    row = next((r for r in client.get("menu", []) if r.get("row_id") == offer.get("row_id")), None)
    if row is None or not row.get("priced"):
        return None, f"offer row {offer.get('row_id')} is not a priced row of the run"
    if not client.get("milestones"):
        return None, "the engine run has no milestones"
    stamped = dict(run.inputs.get("commercial") or {})
    current = json.loads(current_commercial(session, proposal).model_dump_json())
    firm = not auth.is_internal(proposal.organization_id)
    if firm:
        current.pop("approved_rate", None)
        reason = _typed_rate_reason(proposal.billing_rate_override, stamped.pop("approved_rate", None),
                                    bid=proposal.proposal_template == "gov")
        if reason is not None:
            return None, reason
    changed = sorted(key for key in current.keys() | stamped.keys() if str(current.get(key)) != str(stamped.get(key)))
    if changed:
        return None, "the engine run was priced with outdated " + ", ".join(changed) + "; re-run the engines"
    return _view(run, row, client, firm=firm), None


def plan_dated(view: OfferView) -> bool:
    """Whether the start date of this offer is only the day its plan was made: nobody gave it."""
    return bool(view.delivery_blocks) and not view.target_date


def _starting(view: OfferView, start: date, run: EngineRun) -> OfferView:
    """The same work from another first day: every date keeps its number of working days. The saved run does not change."""
    holidays = frozenset(date.fromisoformat(day) for day in run.inputs.get("capacity", {}).get("holidays", []))
    first = date.fromisoformat(view.start_date)

    def moved(row: dict) -> dict:
        if not row.get("end_date"):
            return row
        weeks = working_weeks(first, date.fromisoformat(row["end_date"]), holidays)
        return {**row, "end_date": end_date(start, weeks, holidays).isoformat()}

    return view.model_copy(update={"start_date": start.isoformat(), "row": moved(view.row),
                                   "milestone_dates": [moved(row) for row in view.milestone_dates],
                                   "alternatives": [moved(row) for row in view.alternatives]})


def engine_offer_view(session, proposal) -> OfferView | None:
    view = offer_status(session, proposal)[0]
    from app.services.charts import choices
    from app.services.estimates import store

    if view is None:
        return None
    start = store.start_date(session, proposal) if plan_dated(view) else None
    if start is not None:
        view = _starting(view, start, session.get(EngineRun, UUID(view.run_id)))
    if not choices.new_drawings(proposal):
        return view
    return view.model_copy(update={"weeks_only": plan_dated(view) and start is None, "points_only": view.firm,
                                    "hidden_notes": choices.hidden_notes(proposal)})


NON_ENGINE_GOV_VARIANTS = ("planning_fixed", "thunderstaff_subscription")
STANDARD_UNSET_REASON = "the draft was priced from an engine offer that is no longer set; choose an offer or regenerate the draft"
GOV_UNSET_REASON = "the draft was priced from an engine offer that is no longer set; choose an offer or regenerate the pricing"


def standard_template(session, proposal, draft) -> bool:
    """A standard Hoyack draft: not Gov, not Planning, not a retired variant (shared by offers and WS5 visuals)."""
    from app.schemas.gov import GovProposalDraft
    from app.schemas.proposal_writer import PlanningDraft

    if isinstance(draft, (GovProposalDraft, PlanningDraft)):
        return False
    from app.services import proposal_writer_service as writer
    from app.services.variants import registry

    if registry.retired_variant_campaign(writer._proposal_campaigns(proposal)) is not None:
        return False
    # Stored planning drafts load as plain ProposalDraft; the latest writer run says whether it is planning.
    latest = writer._latest_writer_run(session, proposal.id) if proposal.id else None
    return not writer.is_planning_run(latest)


def offer_applies(session, proposal, draft) -> bool:
    """Whether an engine offer prices this draft at all. Planning and retired-variant drafts ignore offers (WS3c)."""
    from app.schemas.gov import GovProposalDraft

    if isinstance(draft, GovProposalDraft):
        return draft.commercial_variant not in NON_ENGINE_GOV_VARIANTS
    return standard_template(session, proposal, draft)


def stale_reason(session, proposal, draft) -> str | None:
    """Why the export must not ship on this draft's pricing (the engine_stale finding), or None."""
    from app.schemas.gov import GovProposalDraft

    if not offer_applies(session, proposal, draft):
        return None
    view, reason = offer_status(session, proposal)
    if view is not None or reason is not None:
        return reason
    if isinstance(draft, GovProposalDraft):
        return GOV_UNSET_REASON if str(draft.pricing_source or "").startswith("engine:") else None
    return STANDARD_UNSET_REASON if getattr(draft, "engine_run_id", None) else None


def draft_run_mismatch(session, proposal, draft) -> bool:
    """The draft was written from one engine run but the usable offer is now from another (WS3c follow-up)."""
    from app.schemas.gov import GovProposalDraft

    if draft is None or not offer_applies(session, proposal, draft):
        return False
    view = engine_offer_view(session, proposal)
    if view is None:
        return False
    if isinstance(draft, GovProposalDraft):
        source = str(draft.pricing_source or "")
        stamped = source[len("engine:"):] if source.startswith("engine:") else None
    else:
        stamped = getattr(draft, "engine_run_id", None)
    return bool(stamped) and str(stamped) != view.run_id


def _alternatives(menu: list[dict], row: dict) -> list[dict]:
    same = [r for r in menu if r.get("priced") and r.get("selectable") and r["pace"] == row["pace"] and r["row_id"] != row["row_id"]]
    smaller = sorted((r for r in same if r["resources"] < row["resources"]), key=lambda r: r["resources"])[-1:]
    larger = sorted((r for r in same if r["resources"] > row["resources"]), key=lambda r: r["resources"])[:2]
    return [{k: r[k] for k in ("row_id", "resources", "pace", "fee", "end_date", "weeks")} for r in smaller + larger]


def _milestone_dates(start: date, weeks: Decimal, milestones: list[dict], holidays: frozenset, final: date) -> list[dict]:
    total = sum((Decimal(m["hours"]) for m in milestones), Decimal(0))
    days, done = [], Decimal(0)
    for m in milestones:
        done += Decimal(m["hours"])
        days.append(end_date(start, weeks * done / total, holidays) if total > 0 else final)
    days[-1] = final
    for i in range(len(days) - 2, -1, -1):
        days[i] = min(days[i], days[i + 1])
    return [{"id": m["id"], "end_date": d.isoformat()} for m, d in zip(milestones, days)]


def _simulated(outputs: dict) -> bool:
    return (outputs.get("risk") or {}).get("converged") is True


def _ai_work(outputs: dict) -> list[str] | None:
    """The kinds of work whose hours the run lowered because of AI, in client words, or None."""
    from app.services.engine_pricing_render import ACTIVITY_WORDS

    keys = [detail["target"]["coverage_key"].rsplit(".", 1)[-1] for detail in (outputs.get("ai") or {}).get("adjustments", [])]
    order = list(ACTIVITY_WORDS)
    keys = sorted(dict.fromkeys(keys), key=lambda key: order.index(key) if key in order else len(order))
    return [ACTIVITY_WORDS.get(key, key.replace("_", " ")) for key in keys] or None


def _view(run: EngineRun, row: dict, client: dict, *, firm: bool = False) -> OfferView:
    inputs = run.inputs
    approved = inputs.get("commercial", {}).get("approved_rate")
    premium = {item["requirement"]["r_id"] for item in inputs.get("requirements", []) if item["requirement"].get("premium")}
    premium |= {p["package_id"] for p in inputs.get("packages") or [] if p.get("premium")}  # premium package lines (P3)
    milestones = client["milestones"]
    holidays = frozenset(date.fromisoformat(d) for d in inputs.get("capacity", {}).get("holidays", []))
    return OfferView(
        run_id=str(run.id), row=row, milestones=milestones, hours=client["hours"],
        priced_percentile=client.get("priced_percentile", 70),
        phase3="uncertainty" in run.outputs,
        start_date=client["start_date"], target_date=client.get("target_date"),
        # an approved rate is the one rate: there is no separate specialized-item rate to show
        uses_premium=approved is None and any(r in premium for m in milestones for r in m["r_ids"]),
        alternatives=_alternatives(client["menu"], row),
        milestone_dates=_milestone_dates(date.fromisoformat(client["start_date"]), Decimal(row.get("elapsed_weeks", row["weeks"])), milestones,
                                         holidays, date.fromisoformat(row["end_date"])),
        target=client.get("target"),
        bidding_methodology=client.get("bidding_methodology"), delivery_blocks=client.get("delivery_blocks"),
        approved_rate=approved,
        simulated=_simulated(run.outputs), ai_work=_ai_work(run.outputs), firm=firm,
        own_method=(inputs.get("own_method") or {}).get("name"),
    )


def hours_allowance(view) -> HoursAllowance | None:
    """What the price of this offer adds to its expected hours, or None when it adds nothing. For the firm's own pages: no
    client-facing text reads it."""
    expected, priced = Decimal(view.hours["P50"]), Decimal(view.hours[f"P{view.priced_percentile}"])
    if expected <= 0 or priced <= expected:
        return None
    percent = (priced / expected - 1) * 100
    whole = percent.quantize(Decimal(1), ROUND_HALF_UP)
    return HoursAllowance(
        expected_hours=float(expected), percent=float(percent.quantize(Decimal("0.1"), ROUND_HALF_UP)), priced_hours=float(priced),
        text=f"{expected:,.1f} hours + {f'{whole}%' if whole else 'less than 1%'} allowance = {priced:,.1f} hours")


def payment_terms_text(session, proposal, *, today: bool = False) -> str:
    """The proposal's resolved terms as the writer prints them. With none (no stored terms, and a defaults snapshot or
    profile that records none), the hourly sentence of the terms that none stands for: the hourly terms at the seed,
    which the snapshot recorded, not today's live value (owner ruling Q1). `today` reads the workspace's terms as a new
    draft would take them, in place of the snapshot."""
    from app.schemas.org_settings import recorded_payment_terms
    from app.services.company_profile import get_profile
    from app.services.export_check.facts import resolve_terms
    from app.services.identity import in_export_voice
    from app.services.proposal_writer_service import _structured_payment_terms

    profile = get_profile(session, proposal.organization_id)
    terms = profile.default_payment_terms if today and not proposal.payment_terms and not proposal.upwork_safe \
        else resolve_terms(proposal, profile)
    terms = recorded_payment_terms(terms)
    # The engine schedules an advance at EACH milestone start. Only a
    # non-engine fixed-price schedule credits a single deposit at kickoff.
    if (terms.type == "net" and terms.advance_percent and proposal.proposal_template == "default"
            and proposal.pricing_method == "fixed_price"):
        advance = terms.advance_percent
        balance = " and the balance on acceptance" if advance < 100 else ""
        review = f" The client has {terms.review_days} business days to review each delivery." if terms.review_days else ""
        return in_export_voice(
            f"Payment terms: Hoyack will invoice {advance:g}% of each milestone at its start{balance}. "
            f"Invoices are due within {terms.net_days or 30} days.{review}"
        )
    return _structured_payment_terms(terms)


def _resolve_charts(session, proposal, draft, view, mask=None):
    from app.services import charts as chart_service
    from app.services import engagement
    from app.services.charts import choices, ranges

    if not chart_service.wanted(session, proposal, draft):
        return None
    kinds = choices.engine_kinds(proposal, chart_service.data.engine_kinds_for(view))
    if view.weeks_only:
        kinds = tuple("phases" if kind == "timeline" else kind for kind in kinds)
    schedule = engagement.from_offer_view(view, None) if "phases" in kinds else None
    return chart_service.resolve(view, session.get(EngineRun, UUID(view.run_id)), schedule=schedule, kinds=kinds, mask=mask,
                                 cone=lambda: ranges.for_proposal(session, proposal, view, terms=resolved_terms(session, proposal)))


def resolved_terms(session, proposal):
    """The payment terms this proposal prints, for the sentence about a fixed price."""
    from app.services.company_profile import get_profile
    from app.services.export_check.facts import resolve_terms

    return resolve_terms(proposal, get_profile(session, proposal.organization_id))



def engine_cost_model(view: OfferView, scope: dict, pricing_method: str | None = None):
    """The engine row as a PricingCostModel: the one place its figures become one. The render binds it onto every
    engine-priced draft; the writer stores it when the bid carries an approved rate (Updraft checks that table).
    `pricing_method` is carried only at an approved rate, where this model is the stored fee table."""
    from app.schemas.proposal_writer import PricingCostModel
    from app.services import engine_pricing_render as render

    from decimal import Decimal

    from app.services.pricing.money import money, round_half_up

    amounts = view.row["milestone_amounts"]
    total_hours = sum((Decimal(str(m["hours"])) for m in view.milestones), Decimal(0))
    schedule = {}
    if view.approved_rate is not None:  # the stored fee table: schedule figures from the offer row, never schema defaults
        # The weeks the milestone dates use (elapsed weeks when the row has them); a tiny job can quantize to 0.00.
        weeks = max(Decimal(str(view.row.get("elapsed_weeks", view.row["weeks"]))), Decimal("0.01"))
        weekly_hours = round_half_up(total_hours / weeks, 2)  # the planning producer's rounding (pricing/planning.py)
        schedule = {"timeline_weeks": max(int(round_half_up(weeks, 0)), 1), "recommended_weekly_hours": weekly_hours,
                    "weekly_burn": money(Decimal(str(weekly_hours)) * Decimal(str(view.approved_rate)))}
    return PricingCostModel(
        billing_rate=float(view.row["unit"]), total_hours=float(total_hours), **schedule,
        total_budget=float(view.row["fee"]),
        milestones=[{"milestone": m["id"], "scope": render._scope(view, scope, m), "hours": float(m["hours"]),
                     "estimate": float(amounts[m["id"]])} for m in view.milestones],
        **({"pricing_method": pricing_method} if view.approved_rate is not None and pricing_method else {}),
    )


def bind_standard(session, proposal, draft, *, charts: bool = False, mask=None):
    """Render-time engine pricing for a standard draft (WS3c). The stored draft is never changed. `mask` (a str -> str function)
    runs over the chart specs' text before they are drawn: the Upwork-safe export's guard on every printed word."""
    from app.schemas.proposal_writer import ProposalDraft
    from app.services import engine_pricing_render as render
    from app.services.exhibits import TASK_BREAKDOWN_TITLE

    if not isinstance(draft, ProposalDraft) or not offer_applies(session, proposal, draft):
        return draft  # Planning and retired-variant drafts ignore offers
    view = engine_offer_view(session, proposal)
    if view is None:
        return draft
    terms = payment_terms_text(session, proposal)
    engine_charts = _resolve_charts(session, proposal, draft, view, mask) if charts else None
    kinds = tuple(engine_charts["images"]) if engine_charts else ()
    scope = draft.milestone_scope
    stored = draft.pricing_model
    model = engine_cost_model(view, scope, stored.pricing_method if stored is not None and draft.engine_run_id else None)
    exhibits = [e for e in draft.exhibits if not (e.source == "computed" and e.title == TASK_BREAKDOWN_TITLE)]
    return draft.model_copy(update={
        "pricing": render.standard_pricing(view, scope, terms, charts=kinds), "pricing_model": model, "exhibits": exhibits,
        "engine_contract": {"fees": render.contract_fees(view, scope, terms), "schedule": render.contract_schedule(view)},
        "engine_charts": engine_charts,
    })


def gov_price_section(view, scope, terms_text, charts=()):
    from app.services import engine_pricing_render as render
    from app.services.document_profiles import GOV_BY_ID
    from app.services.gov_writer_service import _table

    return _table("price_cost", render.gov_rows(view, scope, list(GOV_BY_ID["price_cost"].columns)), render.gov_content(view, terms_text, charts=charts))


def bind_gov(session, proposal, draft, *, charts: bool = False, mask=None):
    """Render-time engine pricing for a Gov draft (WS3c): replaces price_cost; the stored draft is never changed. `mask` makes the
    chart specs' text Upwork-safe before they are drawn."""
    from app.schemas.gov import BidContext, GovProposalDraft

    if not isinstance(draft, GovProposalDraft) or not offer_applies(session, proposal, draft):
        return draft  # Planning and retired-variant drafts ignore offers
    view = engine_offer_view(session, proposal)
    if view is None:
        return draft
    terms = BidContext.model_validate(proposal.bid_context).payment_terms or payment_terms_text(session, proposal)
    engine_charts = _resolve_charts(session, proposal, draft, view, mask) if charts else None
    price = gov_price_section(view, draft.milestone_scope, terms, charts=tuple(engine_charts["images"]) if engine_charts else ())
    sections = [price if s.id == "price_cost" else s for s in draft.sections]
    return draft.model_copy(update={"sections": sections, "pricing_snapshot": {**draft.pricing_snapshot, "engine_fee": view.row["fee"]},
                                    "engine_charts": engine_charts})


class MilestoneScope(BaseModel):
    id: str
    scope: str


class MilestoneScopes(BaseModel):
    items: list[MilestoneScope]


def describe_line(m: dict) -> str:
    """One milestone of the describe_milestones prompt: its titles today; with a plan, the label, each part and the note."""
    from app.services.engine_pricing_render import end_sentence, parts_detail

    if not m.get("parts"):
        return f"- {m['id']}: " + parts_detail(m)
    text = f"- {m['id']}" + (f" ({m['label']})" if m.get("label") else "") + ": " + parts_detail(m)
    return f"{end_sentence(text)} Condition: {m['note']}" if m.get("note") else text


def describe_milestones(view: OfferView, request, *, session) -> dict[str, str]:
    """One or two plain sentences per engine milestone, written by the writer role's profile (resolved through the
    caller's `session`); {} when the call fails."""
    from app.services import llm_ledger
    from app.services.gov_writer_service import _call_json

    lines = [describe_line(m) for m in view.milestones]
    intro = ("For each milestone below, write one or two plain sentences describing the work it delivers to the client. "
             "Do not mention prices, hours, rates or dates. Use the milestone ids exactly.")
    if any(m.get("note") for m in view.milestones):
        intro += " Each milestone's condition is printed after your sentences; keep your text consistent with it but do not repeat it."
    prompt = intro + "\n" + "\n".join(lines)
    try:
        with llm_ledger.scope(caller="engine.milestones"):  # the proposal and run ids come from the writer run
            result = _call_json(prompt, MilestoneScopes, request, role="writer", session=session)
    except Exception:
        logging.getLogger("app.engine_pricing").warning("milestone descriptions failed; requirement titles will be used", exc_info=True)
        return {}
    known = {m["id"] for m in view.milestones}
    return {item.id: item.scope.strip() for item in result.items if item.id in known and item.scope.strip()}
