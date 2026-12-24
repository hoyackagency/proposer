"""The low and the high behind the cone of uncertainty (17-15 sections 2.2, 2.3 and 2.7).

One range per cone. The firm's own comes from `OWN`, which the estimate fills in: a function (session, proposal) that
returns the shape of section 2.7, or None. Only without one, and only when a person asked for it, the published range for
software estimates is put on the expected hours of a story-point plan.
"""
import math
from collections.abc import Callable
from datetime import date
from decimal import Decimal

from app.estimation.registry import registry
from app.services.charts import choices
from app.services.charts.data import ChartOmitted

def _typed(session, proposal) -> dict | None:
    """The low and high that a person typed for the hours (17-14 step 1c)."""
    from app.services.estimates.figures import own_range

    return own_range(session, proposal)


OWN: list[Callable] = [_typed]
PUBLISHED = ("cone.rc.low", "cone.rc.high")  # a plan that is ready to build
NO_RANGE = "This needs a low and a high figure for the work."
ASK_PUBLISHED = "Uses a published range for software work, not your own figures."
ASK_OWN = "Your client may ask who pays if it takes longer."
TOO_FEW = "This needs at least two milestones or parts."


def own(session, proposal) -> dict | None:
    for read in OWN:
        found = read(session, proposal)
        if found and found.get("steps"):
            return found
    return None


def published(view) -> dict | None:
    """The published range on the expected hours of a story-point offer: by milestone, else by part. None for any other
    offer, or when the registry does not clear the two figures for a client."""
    if view is None or view.bidding_methodology != "story_points" or not view.delivery_blocks or registry().client_blockers(PUBLISHED):
        return None
    low, high = (registry().constant(name).value for name in PUBLISHED)
    blocks = {b.get("package_id") or b["id"]: b for b in view.delivery_blocks}
    if len(view.milestones) >= 2 and sorted(r for m in view.milestones for r in m["r_ids"]) == sorted(blocks):
        start, ends = date.fromisoformat(view.start_date), {d["id"]: d["end_date"] for d in view.milestone_dates}
        unit = "milestone"
        rows = [(m["id"], m.get("label") or " and ".join(m["titles"][:2]) or m["id"],
                 str(round((date.fromisoformat(ends[m["id"]]) - start).days / 7, 2)) if m["id"] in ends else None,
                 sum(Decimal(str(blocks[r]["hours"])) for r in m["r_ids"])) for m in view.milestones]
    else:
        unit, rows = "part", [(b["id"], b["title"], None, Decimal(str(b["hours"]))) for b in view.delivery_blocks]
    steps, total = [], Decimal(0)
    for step_id, label, week, hours in rows:
        total += hours
        steps.append({"id": step_id, "label": label, "week": week, "low": str(total * low), "likely": str(total), "high": str(total * high)})
    return {"basis": "published", "unit": unit, "steps": steps, "with_ai": view.ai_work, "trials": None}


def check(found: dict) -> None:
    """Refuse a range that makes no cone, in the words the card shows."""
    steps = [{key: float(s[key]) for key in ("low", "likely", "high")} for s in found["steps"]]
    if len(steps) < 2:
        raise ChartOmitted(TOO_FEW)
    if not all(math.isfinite(v) for s in steps for v in s.values()) or steps[-1]["likely"] <= 0 \
            or any(not s["low"] <= s["likely"] <= s["high"] for s in steps):
        raise ChartOmitted(NO_RANGE)
    widths = [s["high"] - s["low"] for s in steps]
    if widths[-1] <= 0:
        raise ChartOmitted(NO_RANGE)
    for before, after, step in zip(widths, widths[1:], found["steps"]):
        if after < before - 0.02 * max(widths):
            raise ChartOmitted(f"In the trials the range gets narrower after {step['label']}, so there is no cone to show.")


def fixed_price(proposal, terms) -> bool:
    """A person chose a fixed price, and the payment terms are not by the hour or the month."""
    return getattr(proposal, "pricing_method", None) == "fixed_price" and (terms is None or terms.type in (
        "net", "upwork_escrow", "substantial_completion"))


def for_proposal(session, proposal, view, *, terms=None, prices_hidden: bool = False) -> dict:
    """The range this proposal's cone is drawn from, with `priced` (the price sentence is true). ChartOmitted, in the
    words for the firm, when there is none or when a person has to add it first."""
    graphs = choices.graphs_of(proposal) or []
    found, settled = own(session, proposal), not prices_hidden and fixed_price(proposal, terms)
    if found is not None:
        check(found)
        if "cone_added" not in graphs and not (settled or prices_hidden):
            raise ChartOmitted(ASK_OWN)
    else:
        found = published(view)
        if found is None:
            raise ChartOmitted(NO_RANGE)
        check(found)
        if "cone_published" not in graphs:
            raise ChartOmitted(ASK_PUBLISHED)
    return {**found, "priced": settled}
