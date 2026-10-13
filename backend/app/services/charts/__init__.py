"""WS4 charts: specs (data), Chromium rendering (render) and per-export resolution."""

import logging

from app.services.charts import data, render

log = logging.getLogger("app.charts")
BUILDERS = {"heatmap": lambda view, run: data.heatmap_spec(view, run),
            "timeline": lambda view, run: data.timeline_spec(view),
            "cone": lambda view, run: data.cone_spec(view, run)}


def resolve(view, run) -> dict:
    """Build and render every chart; failures become omissions, never exceptions."""
    images, omitted = {}, []
    for kind in data.KINDS:
        try:
            images[kind] = render.render_chart(BUILDERS[kind](view, run))
        except data.ChartOmitted as exc:
            omitted.append((kind, str(exc.args[0]) if exc.args else "unavailable"))
        except Exception:
            log.warning("chart %s failed", kind, exc_info=True)
            omitted.append((kind, "the chart could not be drawn"))
    return {"images": images, "omitted": omitted}


def wanted(session, proposal, draft) -> bool:
    from app.services.engine_pricing import engine_offer_view, offer_applies

    return bool(getattr(proposal, "include_charts", True)) and offer_applies(session, proposal, draft) \
        and engine_offer_view(session, proposal) is not None
