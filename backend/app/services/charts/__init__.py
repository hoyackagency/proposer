"""WS4 charts: specs (data), Chromium rendering (render) and per-export resolution. WS12 adds schedule charts; the layout kit adds a
third source (resolve_kit): kinds drawn from the kit's rows or the bound schedule."""

import dataclasses
import logging
from typing import Literal

from app.services import design_tokens
from app.services.charts import data, render, uncertainty

log = logging.getLogger("app.charts")
MAX_CHARTS = 5  # kinds_for's truncation only; the layout pass's budget (Limits.max_charts) counts kit-added charts and tables only
BUILDERS = {"heatmap": lambda view, run, schedule: data.heatmap_spec(view, run),
            "timeline": lambda view, run, schedule: data.timeline_spec(view),
            "cone": lambda view, run, schedule: data.cone_spec(view, run),
            "story_points": lambda view, run, schedule: data.story_points_spec(view),
            "team_options": lambda view, run, schedule: data.team_options_spec(view),
            "phases": lambda view, run, schedule: data.phases_spec(schedule),
            "hours": lambda view, run, schedule: data.hours_spec(schedule),
            # It prints only on the glance page (engagement_binding): drawn at the glance height, never scaled by CSS.
            "investment": lambda view, run, schedule: data.investment_spec(schedule, height=design_tokens.GLANCE_CHART_HEIGHT_PX)}
# The spec key holding each kind's rows, so the planner can feed registry.choose from a drawn chart.
ROWS_KEY = {"pricing_bar": "parts", "kpi_before_after": "bars", "phases": "bars", "hours": "bars", "timeline": "bars",
            "investment": "points", "risk_heatmap": "points", "milestone": "points", "cone": "points", "phase_gate": "phases", "heatmap": "rows",
            "uncertainty_cone": "steps", "team_options": "rows"}
_KIT_BUILDERS = {"pricing_bar": lambda c, schedule: data.stacked_spec(schedule),
                 "milestone": lambda c, schedule: data.milestone_spec(schedule),
                 "kpi_before_after": lambda c, schedule: data.kpi_spec(c.rows or [], c.assumption or ""),
                 "risk_heatmap": lambda c, schedule: data.riskmap_spec(c.rows or []),
                 "phase_gate": lambda c, schedule: data.phase_gate_spec(c.rows or [])}
STRETCH_BUILDERS = {"pricing_bar": lambda schedule, height: data.stacked_spec(schedule, height=height)}
_NEEDS_SCHEDULE = ("pricing_bar", "milestone", *data.SCHEDULE_KINDS)
_RESOLVE_ENGINE_KINDS = (*data.ENGINE_KINDS, "story_points", "team_options")
_MASKED_ROWS = ("parts", "bars", "points", "phases", "rows", "blocks", "steps", "notes")


def _masked(spec: dict, mask) -> dict:
    """The spec with `mask` (a str -> str function) applied to its printed text: title, caption, alt, assumption and every string in
    the row dicts (recursively through lists), so the SVG and the PNG carry what the figcaption prints."""
    if mask is None:
        return spec

    def walk(value):
        if isinstance(value, str):
            return mask(value)
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value

    out = dict(spec)
    for key in ("title", "caption", "alt", "assumption", "source"):
        if isinstance(out.get(key), str):
            out[key] = mask(out[key])
    for key in _MASKED_ROWS:
        if key in out:
            out[key] = walk(out[key])
    return out


masked_spec = _masked  # the public name: document_service masks the glance chart it redraws at the fit height


def _masked_sources(view, schedule, mask):
    """Labels masked at full length: builders print them whole; drawings shorten by whole words."""
    if mask is None:
        return view, schedule
    if dataclasses.is_dataclass(schedule):
        schedule = dataclasses.replace(schedule, phases=[dataclasses.replace(p, label=mask(p.label)) for p in schedule.phases])
    if view is not None and getattr(view, "milestones", None):
        def milestone(m: dict) -> dict:
            out = dict(m)
            if isinstance(out.get("label"), str):
                out["label"] = mask(out["label"])
            if isinstance(out.get("titles"), list):
                out["titles"] = [mask(t) if isinstance(t, str) else t for t in out["titles"]]
            return out
        view = view.model_copy(update={"milestones": [milestone(m) for m in view.milestones]})
    return view, schedule


def resolve(view=None, run=None, *, schedule=None, kinds: tuple[str, ...] = data.ENGINE_KINDS, mask=None,
            cone=None) -> dict:
    """Build and render the requested charts; failures become omissions, never exceptions.

    Engine kinds need view and run, schedule kinds need schedule. `resolve(view, run)` keeps WS4's engine behaviour.
    `cone` returns the range of the cone of uncertainty (ranges.for_proposal), or raises ChartOmitted with the reason.
    """
    images, omitted = {}, []
    view_reason = schedule_reason = None
    try:
        view, _ = _masked_sources(view, None, mask)
    except data.ChartOmitted as exc:
        view_reason = str(exc.args[0]) if exc.args else "unavailable"
    try:
        _, schedule = _masked_sources(None, schedule, mask)
    except data.ChartOmitted as exc:
        schedule_reason = str(exc.args[0]) if exc.args else "unavailable"
    # Specs (builders and masks may read ORM objects) are built here in the caller's thread; only the drawing runs in the
    # bounded pool (FB-32). Results and omissions keep the order of `kinds`.
    outcome: dict[str, object] = {}
    specs: dict[str, dict] = {}
    for kind in kinds:
        try:
            if kind in _RESOLVE_ENGINE_KINDS and view_reason is not None:
                raise data.ChartOmitted(view_reason)
            if kind in data.SCHEDULE_KINDS and schedule_reason is not None:
                raise data.ChartOmitted(schedule_reason)
            if kind in data.SCHEDULE_KINDS and schedule is None:
                raise data.ChartOmitted("the engagement schedule is unavailable")
            if kind in _RESOLVE_ENGINE_KINDS and (view is None or run is None):
                raise data.ChartOmitted("the engine offer is unavailable")
            if kind == "uncertainty_cone":
                if cone is None:
                    raise data.ChartOmitted("there is no low and high for the hours")
                specs[kind] = _masked(uncertainty.spec(cone()), mask)
                continue
            specs[kind] = _masked(BUILDERS[kind](view, run, schedule), mask)
        except Exception as exc:  # noqa: BLE001 - recorded below as an omission
            outcome[kind] = exc
    outcome.update(zip(specs, render.render_many(list(specs.values()))))
    for kind in kinds:
        if kind not in outcome:
            continue
        result = outcome[kind]
        if not isinstance(result, BaseException):
            images[kind] = result
        elif isinstance(result, data.ChartOmitted):
            omitted.append((kind, str(result.args[0]) if result.args else "unavailable"))
        else:
            log.warning("chart %s failed", kind, exc_info=result)
            omitted.append((kind, "the chart could not be drawn"))
    return {"images": images, "omitted": omitted}


def resolve_kit(candidates, schedule, *, cache_dir=None, mask=None) -> dict:
    """The third source: draw the charts the layout kit nominates (duck-typed candidates with .kind, .rows, .assumption). Returns
    {"images": {kind: ChartImage}, "rows": {kind: [row dicts]}, "omitted": [(kind, reason)]}. The first candidate of a kind wins;
    tables and unrendered kinds are ignored (the HTML stage prints them); engine kinds print only with an adopted offer. `mask` runs
    over every printed string before the render (spec §5.6, A6). Failures become omissions, never exceptions."""
    images, rows, omitted, seen = {}, {}, [], set()
    schedule_reason = None
    try:
        _, schedule = _masked_sources(None, schedule, mask)
    except data.ChartOmitted as exc:
        schedule_reason = str(exc.args[0]) if exc.args else "unavailable"
    for candidate in candidates:
        kind = candidate.kind
        if kind in seen or not (kind in _KIT_BUILDERS or kind in data.SCHEDULE_KINDS or kind in _RESOLVE_ENGINE_KINDS):
            continue
        seen.add(kind)
        try:
            if kind in _RESOLVE_ENGINE_KINDS:
                raise data.ChartOmitted("engine charts print only with an adopted offer")
            if kind in _NEEDS_SCHEDULE and schedule_reason is not None:
                raise data.ChartOmitted(schedule_reason)
            if kind in _NEEDS_SCHEDULE and schedule is None:
                raise data.ChartOmitted("the engagement schedule is unavailable")
            spec = _KIT_BUILDERS[kind](candidate, schedule) if kind in _KIT_BUILDERS else BUILDERS[kind](None, None, schedule)
            spec = _masked(spec, mask)
            images[kind] = render.render_chart(spec, cache_dir=cache_dir)
            rows[kind] = spec[ROWS_KEY[kind]]
        except data.ChartOmitted as exc:
            omitted.append((kind, str(exc.args[0]) if exc.args else "unavailable"))
        except Exception:
            log.warning("chart %s failed", kind, exc_info=True)
            omitted.append((kind, "the chart could not be drawn"))
    return {"images": images, "rows": rows, "omitted": omitted}


def redraw_kit(kind: str, schedule, *, height: int, cache_dir=None, mask=None) -> render.ChartImage | None:
    """Redraw a stretchable schedule chart through the same masks and cache as resolve_kit."""
    if kind not in STRETCH_BUILDERS or schedule is None:
        return None
    try:
        _, schedule = _masked_sources(None, schedule, mask)
        spec = _masked(STRETCH_BUILDERS[kind](schedule, height), mask)
        return render.render_chart(spec, cache_dir=cache_dir)
    except data.ChartOmitted:
        return None
    except Exception:
        log.warning("chart %s redraw failed", kind, exc_info=True)
        return None


def kinds_for(basis: Literal["engine", "model"], schedule) -> tuple[str, ...]:
    """The model path draws phases (never hours beside it: Q1, owner 2026-10-27) and investment.

    The engine path draws the engine charts plus investment.
    """
    drawn = []
    if basis == "model":
        if not data.is_trivial_for_charts(schedule):
            drawn += ["phases"]
    else:
        drawn += list(data.ENGINE_KINDS)
    if len(schedule.invoices) >= 2:
        drawn.append("investment")
    return tuple(drawn)[:MAX_CHARTS]


def wanted(session, proposal, draft) -> bool:
    """Whether this export draws charts: a standard draft whenever charts are on (WS12); Gov only with a usable offer (WS4)."""
    from app.schemas.gov import GovProposalDraft
    from app.schemas.proposal_writer import ProposalDraft
    from app.services.engine_pricing import engine_offer_view, offer_applies, standard_template

    if not getattr(proposal, "include_charts", True):
        return False
    if isinstance(draft, GovProposalDraft):
        return offer_applies(session, proposal, draft) and engine_offer_view(session, proposal) is not None
    return isinstance(draft, ProposalDraft) and standard_template(session, proposal, draft)
