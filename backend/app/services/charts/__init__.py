"""WS4 charts: specs (data), Chromium rendering (render) and per-export resolution. WS12 adds schedule charts."""

import logging
from typing import Literal

from app.services import design_tokens
from app.services.charts import data, render

log = logging.getLogger("app.charts")
MAX_CHARTS = 4
BUILDERS = {"heatmap": lambda view, run, schedule: data.heatmap_spec(view, run),
            "timeline": lambda view, run, schedule: data.timeline_spec(view),
            "cone": lambda view, run, schedule: data.cone_spec(view, run),
            "phases": lambda view, run, schedule: data.phases_spec(schedule),
            "hours": lambda view, run, schedule: data.hours_spec(schedule),
            # It prints only on the glance page (engagement_binding): drawn at the glance height, never scaled by CSS.
            "investment": lambda view, run, schedule: data.investment_spec(schedule, height=design_tokens.GLANCE_CHART_HEIGHT_PX)}


def resolve(view=None, run=None, *, schedule=None, kinds: tuple[str, ...] = data.ENGINE_KINDS) -> dict:
    """Build and render the requested charts; failures become omissions, never exceptions.

    Engine kinds need view and run, schedule kinds need schedule. `resolve(view, run)` keeps WS4's engine behaviour.
    """
    images, omitted = {}, []
    for kind in kinds:
        try:
            if kind in data.SCHEDULE_KINDS and schedule is None:
                raise data.ChartOmitted("the engagement schedule is unavailable")
            if kind in data.ENGINE_KINDS and (view is None or run is None):
                raise data.ChartOmitted("the engine offer is unavailable")
            images[kind] = render.render_chart(BUILDERS[kind](view, run, schedule))
        except data.ChartOmitted as exc:
            omitted.append((kind, str(exc.args[0]) if exc.args else "unavailable"))
        except Exception:
            log.warning("chart %s failed", kind, exc_info=True)
            omitted.append((kind, "the chart could not be drawn"))
    return {"images": images, "omitted": omitted}


def kinds_for(basis: Literal["engine", "model"], schedule) -> tuple[str, ...]:
    """The charts a document carries: model path draws the schedule charts, engine path the engine charts plus investment."""
    drawn = []
    if basis == "model":
        if not data.is_trivial_for_charts(schedule):
            drawn += ["phases", "hours"]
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
