"""The card "What this proposal shows" (17-15): every graph with its state and the reason in plain words, and the one place
that changes the choice. The states come from the builders and the two filters the files use, without drawing anything."""
import math
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlmodel import Session

from app.models import Client, Proposal
from app.schemas.gov import GovProposalDraft
from app.schemas.shows import Graph, Note
from app.services.charts import choices, data, ranges, uncertainty
from app.services.commercial import draft_types_prices
from app.services.offers import SENT_LOCK, is_draft

State = Literal["ready", "if_room", "preparing", "no_data", "add_first", "left_out_wording", "off_hidden_prices"]
HIDDEN = "Off because this proposal hides its prices."
NOT_WRITTEN = "We can tell once the proposal is written."
MARKETPLACE = "Left out to follow the marketplace's rules."
WORDING = "Left out because its wording does not pass the export checks."
NO_HOURS = "This needs hours. You set the prices yourself in this proposal."
NO_PRICES = "This page lists your prices. Add one first."
TYPED = {"results": "Nothing in this proposal fits a results graph.", "risks": "Nothing in this proposal fits a risk map.",
         "gates": "Nothing in this proposal fits a phases graph."}


class GraphState(BaseModel):
    name: str  # what PATCH takes, except the cone's [Add] (`add_as`)
    label: str
    on: bool
    state: State
    reason: str | None = None  # why it is not in the document, or what it uses when it is
    money: bool = False
    add_as: str | None = None  # the name that adds this graph, when a person has to add it


class NoteState(BaseModel):
    name: Note
    label: str
    on: bool


class ShowsRead(BaseModel):
    editable: bool
    locked_reason: str | None = None
    older: bool  # made before the choice existed: it prints the older drawings
    glance: bool
    glance_reason: str | None = None  # why the page is not there although it is on
    visuals: bool
    chosen: list[Graph]  # the stored names, to change and send back whole
    graphs: list[GraphState]
    notes: list[NoteState]  # empty without an automatic price
    warning: str | None = None


class ShowsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_glance: bool | None = None
    include_visuals: bool | None = None
    graphs: list[Graph] | None = None
    notes: list[Note] | None = None
    use_new_graphs: bool = False


NOTES: dict[Note, str] = {"hours": "How many hours we expect, and how many the price covers", "teams": "Other team sizes, with their prices"}


def _omitted(exc: data.ChartOmitted) -> str:
    return str(exc.args[0]) if exc.args else "This graph could not be drawn. Try again."


def _spec_state(build, mask, texts_pass) -> tuple[State, str | None, dict | None]:
    from app.services import charts
    try:
        spec = build()
    except data.ChartOmitted as exc:
        return "no_data", _omitted(exc), None
    try:
        charts.masked_spec(spec, mask)
    except data.ChartOmitted:
        return "left_out_wording", MARKETPLACE, None
    return ("ready", None, spec) if texts_pass(spec) else ("left_out_wording", WORDING, None)


def read(session: Session, proposal: Proposal) -> ShowsRead:
    from app.services import document_service as docs
    from app.services import engagement_binding
    from app.services.engine_pricing import bind_standard, engine_offer_view, resolved_terms

    draft = docs.latest_proposal_draft(session, proposal.id)
    gov = isinstance(draft, GovProposalDraft) or proposal.proposal_template == "gov"
    view = engine_offer_view(session, proposal)
    schedule, listed = None, False
    if draft is not None and not gov:
        bound = engagement_binding.bind(session, proposal, bind_standard(session, proposal, draft), charts=False)
        schedule = (getattr(bound, "engagement", None) or {}).get("schedule")
        listed = "typed" in (getattr(bound, "engagement", None) or {})
    hidden = bool(schedule is not None and schedule.prices_hidden)
    glance_on, chosen = bool(proposal.include_glance), choices.graphs_of(proposal)
    older = not choices.new_drawings(proposal)
    names = [] if not proposal.include_charts else [*choices.PRINTS, "advisory"] if chosen is None else chosen
    mask = docs._chart_mask(proposal, session.get(Client, proposal.client_id))

    def texts_pass(spec: dict) -> bool:
        words = "\n".join(str(spec.get(key) or "") for key in ("title", "caption", "alt"))
        return not docs._text_rule_hits(docs.GLANCE_HEADING if spec["kind"] == "investment" else "Pricing", words)

    def spec_of(build):
        return _spec_state(build, mask, texts_pass)

    def cone() -> tuple[State, str | None, str | None]:
        if older:
            if view is None:
                return "no_data", ranges.NO_RANGE, None
            return "ready", "Older drawing.", None
        try:
            found = ranges.for_proposal(session, proposal, view, terms=resolved_terms(session, proposal), prices_hidden=hidden)
        except data.ChartOmitted as exc:
            reason = _omitted(exc)
            add = {ranges.ASK_OWN: "cone_added", ranges.ASK_PUBLISHED: "cone_published"}.get(reason)
            return ("add_first" if add else "no_data"), reason, add
        state, reason, spec = spec_of(lambda: uncertainty.spec(found))
        if spec is None:
            return state, reason, None
        last = spec["steps"][-1]
        source = "a published range" if found["basis"] == "published" else "your own figures"
        return "ready", f"{last['low']:,g} to {last['high']:,g} hours, {source}", None

    def timeline() -> tuple[State, str | None]:
        if view is not None:
            state, reason, spec = spec_of(lambda: data.timeline_spec(view))
            if spec is None:
                return state, reason
            count = len(spec["bars"])
        elif schedule is None:
            return "no_data", NO_HOURS
        elif data.is_trivial_for_charts(schedule):
            return "no_data", "This needs at least two milestones over two weeks or more."
        else:
            count = len(schedule.phases)
        weeks = max(math.ceil(schedule.timeline_weeks - 1e-9), 1) if schedule is not None else None
        return "ready", f"{count} milestone{'' if count == 1 else 's'}" + (f", {weeks} week{'' if weeks == 1 else 's'}" if weeks else "")

    def payments() -> tuple[State, str | None]:
        if hidden:
            return "off_hidden_prices", HIDDEN
        if gov:
            return "no_data", "Formal bids don't use the at-a-glance page."
        if schedule is None:
            return "no_data", NO_HOURS
        if len(schedule.invoices) < 2:
            return "no_data", "There is only one invoice."
        if not docs.glance_wanted(proposal, draft):
            return "no_data", "This is on the at-a-glance page, which is off."
        return spec_of(lambda: data.investment_spec(schedule))[:2]

    def if_room(name: str) -> tuple[State, str | None]:
        if name == "price_split":
            if hidden:
                return "off_hidden_prices", HIDDEN
            if schedule is None or len(schedule.phases) < 3:
                return "no_data", "This needs three or more priced milestones."
            return "if_room", "Added if a page has room."
        run = docs._latest_writer_run(session, proposal.id)
        kit, kit_state = docs._layout_kit(session, proposal.id, docs.json.loads(run.output_json)) if run is not None else (None, None)
        if kit is None:
            return "preparing", "Still being prepared." if str(kit_state) == "running" else "Not checked since your last edit."
        if not any(c.kind in choices.PRINTS[name] for c in kit.candidates):
            return "no_data", TYPED[name]
        return "if_room", "Added if a page has room."

    out = []
    for name in choices.PRINTS:
        if gov and name in choices.IF_ROOM:
            continue
        add = None
        if draft is None:
            state, reason = "no_data", NOT_WRITTEN
        elif gov and view is None:
            state, reason = "no_data", "Formal bids show graphs only with an automatic price."
        elif name == "cone":
            state, reason, add = cone()
        elif name == "timeline":
            state, reason = timeline()
        elif name == "payments":
            state, reason = payments()
        elif name == "team_sizes":
            state, reason = ("off_hidden_prices", HIDDEN) if hidden else ("no_data", "This estimate has one team size.") \
                if view is None else spec_of(lambda: data.team_options_spec(view))[:2]
        elif name == "points":
            state, reason = ("no_data", "This needs an estimate in story points.") \
                if view is None or view.bidding_methodology != "story_points" else spec_of(lambda: data.story_points_spec(view))[:2]
        else:
            state, reason = if_room(name)
        on = any(c in names for c in choices.CONES) if name == "cone" else name in names
        out.append(GraphState(name=name, label=choices.LABELS[name], on=on, state=state, reason=reason,
                              money=name in choices.MONEY, add_as=add))
    points = next((g for g in out if g.name == "points"), None)
    taken = choices.hidden_notes(proposal)
    editable = is_draft(proposal)
    glance_reason = None
    if gov:
        glance_reason = "Formal bids don't use the at-a-glance page."
    elif draft is None:
        glance_reason = NOT_WRITTEN
    elif getattr(draft, "short_bid", False):
        glance_reason = "Short bids don't use the at-a-glance page."
    elif schedule is None and not listed:
        glance_reason = NO_PRICES if draft_types_prices(draft) and not older else NO_HOURS
    return ShowsRead(
        editable=editable, locked_reason=None if editable else SENT_LOCK, older=older, glance=glance_on, glance_reason=glance_reason,
        visuals=bool(proposal.include_visuals), chosen=names, graphs=out,
        notes=[NoteState(name=name, label=label, on=name not in taken) for name, label in NOTES.items()
               if view is not None and (name != "teams" or view.alternatives)],
        warning="Your client can work out your hours per point from this."
        if view is not None and view.firm and points is not None and points.on and points.state == "ready" else None)


def save(session: Session, proposal_id: UUID, change: ShowsUpdate) -> Proposal | None:
    """Store the choice, with the row locked so a redraft that runs keeps it. ValueError when the proposal was sent."""
    from app.services import defaults_snapshot, settings_store

    proposal = defaults_snapshot._locked(session, proposal_id)
    if proposal is None:
        return None
    if not is_draft(proposal):
        raise ValueError(SENT_LOCK)
    if change.include_glance is not None:
        proposal.include_glance = change.include_glance
    if change.include_visuals is not None:
        proposal.include_visuals = change.include_visuals
    if change.graphs is not None or change.notes is not None or change.use_new_graphs:
        organization_id = settings_store.organization_for(session, proposal)
        snapshot = proposal.defaults_snapshot or defaults_snapshot.current_defaults(session, organization_id).model_dump(mode="json")
        shows = dict(snapshot.get("shows") or {"v": 1, "drawings": "old", "graphs": None, "cover": None})
        if change.use_new_graphs:
            shows = {**shows, "drawings": "new", "graphs": defaults_snapshot.starting_shows(session, organization_id)["graphs"]}
        if change.graphs is not None:
            shows["graphs"] = list(dict.fromkeys(change.graphs))
        if change.notes is not None:
            shows["notes"] = list(dict.fromkeys(change.notes))
        if change.graphs is not None or change.use_new_graphs:  # a note alone leaves graphs that are off, off
            proposal.include_charts = bool(shows["graphs"])
        proposal.defaults_snapshot = {**snapshot, "shows": shows}
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal
