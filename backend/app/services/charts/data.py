"""Client-safe chart specs from an engine offer (WS4). Pure: no browser, no database."""

import math
import re
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal

from app.estimation.engine.uncertainty import multiplier, normal_cdf, sigmas
from app.estimation.registry import registry
from app.services.engagement import (
    WEEKS_PER_MONTH, EngagementSchedule, _cents, _clip, _hidden_months, _invoice_label, _invoice_money,
    _price, _when, is_trivial_for_charts, pricing_hours,
    weeks_shown, weeks_text,
)
from app.services.engine_pricing_render import day, effort_range, money, team
from app.services.engine_runs.calendar import end_date, working_weeks
from app.services.identity import current_identity, export_name

ENGINE_KINDS = ("heatmap", "timeline", "cone")
SCHEDULE_KINDS = ("phases", "hours", "investment")
KINDS = ENGINE_KINDS + SCHEDULE_KINDS
WIDTH = 624
# The seed's source caption. Specs built before captions followed the export identity carry it, and render maps it.
SOURCE = "Hoyack estimate"
CONE_PERCENTILES = (10, 20, 30, 50, 70, 80, 90)
MONTE_CARLO_CONE_OMISSION = "Monte Carlo uncertainty does not use the legacy maturity cone"
MAX_ROWS = 8
MAX_MONTHS = 24
# The layout kit's kinds (the catalog page's ids, also the script file names); KINDS stays the original six marker kinds.
KIT_KINDS = ("pricing_bar", "kpi_before_after", "risk_heatmap", "phase_gate", "milestone")
# A row chart draws head + per * rows pixels high. layout.registry computes a chart's share of the page from these same
# numbers (P26), so the height it tests and the height a spec draws cannot drift apart.
ROW_PX = {"phases": (70, 30), "hours": (60, 26), "timeline": (70, 30), "heatmap": (90, 34), "kpi_before_after": (72, 30)}
KPI_HEAD_PX, KPI_ROW_PX = ROW_PX["kpi_before_after"]
CONE_HEIGHT = 300
STACKED_HEIGHT = 150
MAX_PARTS = 8
MAX_KPI_PAIRS = 3  # 72 + 30 x 3 = 162 px keeps the page's quarter footprint
RISKMAP_HEIGHT = 320
MIN_RISKS, MAX_RISKS = 5, 9  # the page's "5 risks or more"; one dot per cell at most
PHASE_GATE_HEIGHT = 260
MILESTONE_HEIGHT = 150
LEVELS = ("Low", "Medium", "High")
KPI_FORBIDDEN = re.compile(r"\$|\bROI\b|saving|payback", re.I)
TIE_TITLE = "{a} and {b} are each {pct}% of the {total} investment"
MANY_TIE_TITLE = "{n} milestones are each {pct}% of the {total} investment"
PAYMENT_HOLDBACK_TITLE = "{pct}% of the fee is invoiced at {trigger}"
PAYMENT_TITLE = "{n} payments; the largest, {label}, is {pct}% of the fee"
INVESTMENT_TITLE_HOLDBACKS = ("Final", "Substantial completion")
INVESTMENT_CAPTION = "Each bar is one invoice: its amount, its share of the fee and when it is issued."
GROUPED_INVESTMENT_CAPTION = "Bars show invoice amounts and fee shares; some combine monthly invoices."
WEEKLY_INVESTMENT_CAPTION = "Each bar combines one month of weekly Upwork billing: its amount and its share of the fee."
WEEKLY_PAYMENT_TITLE = "{n} weekly billings over {months} months; the largest month is {pct}% of the fee"
PLANNED_CAPTION = "Bars show each milestone's planned weeks; overlapping bars run in parallel."
DERIVED_CAPTION = "Each bar runs from the end of the previous milestone to that milestone's estimated completion."
STACKED_TITLE = "{largest} is {pct}% of the {total} investment"  # the catalog page's pricing_bar template
KPI_TITLE = "{metric} moves from {current} to {target} {unit}"
RISKMAP_TITLE = "{hot} of {n} risks in the high-likelihood, high-impact corner"
PHASE_GATE_TITLE = "Each of {n} phases ends at a gate the client signs"  # the page's
MILESTONE_TITLE = "{n} checkpoints take the work from {start} to {end} in {weeks}"  # the page's


class ChartOmitted(Exception):
    """A chart cannot be drawn; .args[0] is the client-safe reason."""


def source_caption() -> str:
    """Every chart's source caption under the current export identity: "<workspace name> estimate" (the seed keeps
    "Hoyack estimate"), or "Estimate" when the workspace has no name."""
    name = export_name(current_identity())
    return f"{name} estimate" if name else "Estimate"


def row_height(kind: str, rows: int) -> int:
    head, per = ROW_PX[kind]
    return head + per * rows


def _state(run) -> str:
    return run.inputs["maturity"]["state"]


def _holidays(run) -> frozenset[date]:
    return frozenset(date.fromisoformat(d) for d in run.inputs.get("capacity", {}).get("holidays", []))


def _reject_monte_carlo_cone(run) -> None:
    uncertainty = run.outputs.get("uncertainty") or {}
    if uncertainty.get("method") == "monte_carlo":
        raise ChartOmitted(MONTE_CARLO_CONE_OMISSION)


def _rate(row: dict, priced_hours: Decimal) -> Decimal:
    weeks = Decimal(str(row.get("elapsed_weeks", row["weeks"])))  # a mixed row's waits lengthen its elapsed time
    if weeks <= 0:
        raise ChartOmitted("a team size has no duration")
    return priced_hours / weeks


def effort_cdf(hours: Decimal, base: Decimal, state: str, reg) -> Decimal:
    """P(total effort <= hours) under the engine's split lognormal centred on the P50 base."""
    if hours <= 0:
        return Decimal(0)
    up, down = sigmas(state, reg)
    x = (hours / base).ln()
    return normal_cdf(x / (up if x >= 0 else down))


def _month_end(year: int, month: int) -> date:
    return date(year, month, monthrange(year, month)[1])


def _months(start: date, last: date) -> list[date]:
    ends, y, m = [], start.year, start.month
    while len(ends) < MAX_MONTHS:
        ends.append(_month_end(y, m))
        if ends[-1] >= last:
            break
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    if len(ends) < MAX_MONTHS:  # one more month past the latest end
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        ends.append(_month_end(y, m))
    return ends


def cone_spec(view, run) -> dict:
    _reject_monte_carlo_cone(run)
    reg = registry()
    percentile = view.priced_percentile
    base, selected = Decimal(view.hours["P50"]), Decimal(view.hours[f"P{percentile}"])
    if base <= 0 or selected <= 0:
        raise ChartOmitted("the estimate has no hours")
    state, start, holidays = _state(run), date.fromisoformat(view.start_date), _holidays(run)
    rate = _rate(view.row, selected)
    points = []
    for p in CONE_PERCENTILES:
        h = Decimal(view.hours[f"P{p}"]) if p in (50, 70, 80) else (base * multiplier(state, p, reg)).quantize(Decimal("0.1"))
        points.append({"p": p, "hours": str(h), "date": end_date(start, h / rate, holidays).isoformat(),
                       "marked": p in (50, 70, 80)})
    for prev, nxt in zip(points, points[1:]):  # the run's quoted hours anchor 50/70/80; keep the band strictly rising
        if Decimal(nxt["hours"]) <= Decimal(prev["hours"]):
            if nxt["marked"]:
                raise ChartOmitted("the estimate range is not increasing")
            nxt["hours"] = str(Decimal(prev["hours"]) + Decimal("0.1"))
            nxt["date"] = end_date(start, Decimal(nxt["hours"]) / rate, holidays).isoformat()
    text = effort_range(view)
    return {
        "kind": "cone", "title": "Estimated effort and finish date",
        "caption": text, "alt": text,
        "source": source_caption(), "width": WIDTH, "height": CONE_HEIGHT, "priced": percentile, "points": points,
    }


def _menu_rows(view, run) -> list[dict]:
    menu = run.outputs["client"]["menu"]
    same = [r for r in menu if r.get("priced") and r.get("selectable") and r["pace"] == view.row["pace"]]
    if not any(r["row_id"] == view.row["row_id"] for r in same):
        same.append(view.row)
    same.sort(key=lambda r: (abs(r["resources"] - view.row["resources"]), r["resources"]))
    return sorted(same[:MAX_ROWS], key=lambda r: r["resources"])


def heatmap_spec(view, run) -> dict:
    _reject_monte_carlo_cone(run)
    reg, state, holidays = registry(), _state(run), _holidays(run)
    percentile = view.priced_percentile
    base, selected = Decimal(view.hours["P50"]), Decimal(view.hours[f"P{percentile}"])
    if base <= 0:
        raise ChartOmitted("the estimate has no hours")
    rows = _menu_rows(view, run)
    if len(rows) < 2:
        raise ChartOmitted("only one team size is available")
    start = date.fromisoformat(view.start_date)
    last = max(date.fromisoformat(r["end_date"]) for r in rows)
    ends = _months(start, last)
    weeks = [working_weeks(start, e, holidays) for e in ends]
    out_rows = []
    for r in rows:
        rate = _rate(r, selected)
        cells = [float(min(Decimal(1), max(Decimal(0), effort_cdf(rate * w, base, state, reg)))) for w in weeks]
        out_rows.append({"label": team(r["resources"], r["pace"]), "price": money(r["fee"]),
                         "offer": r["row_id"] == view.row["row_id"], "cells": [round(c, 3) for c in cells]})
    target_index = None
    if view.target_date:
        target = date.fromisoformat(view.target_date)
        target_index = next((i for i, e in enumerate(ends) if e >= target and target >= start), None)
    offer = next(r for r in out_rows if r["offer"])
    offer_end = date.fromisoformat(view.row["end_date"])
    end_index = next((i for i, e in enumerate(ends) if e >= offer_end), len(ends) - 1)
    by_target = f" and {round(offer['cells'][target_index] * 100)}% by the target date" if target_index is not None else ""
    if not view.phase3 and percentile == 70:
        title = "Chance of finishing by each month, by team size"
        caption = "Each cell is the estimated chance of finishing by the end of that month. The outlined row is our offer."
        alt = (f"Our offer ({offer['label']}, {offer['price']}) has a {round(offer['cells'][end_index] * 100)}% chance of finishing by "
               f"{ends[end_index]:%B %Y}{by_target}.")
    else:
        title = "Estimated chance of finishing by each month, by team size"
        caption = ("Each cell is the estimated chance of finishing by the end of that month. It rests on this estimate's own "
                   "assumptions, not on measured results. The outlined row is our offer.")
        alt = (f"Our offer ({offer['label']}, {offer['price']}) has an estimated {round(offer['cells'][end_index] * 100)}% chance of "
               f"finishing by {ends[end_index]:%B %Y}{by_target}. This rests on the estimate's own assumptions, not on measured results.")
    return {
        "kind": "heatmap", "title": title, "caption": caption, "alt": alt,
        "source": source_caption(), "width": WIDTH, "height": row_height("heatmap", len(out_rows)),
        "months": [{"label": f"{e:%b %Y}", "end": e.isoformat()} for e in ends],
        "rows": out_rows, "target_index": target_index,
    }


def timeline_spec(view) -> dict:
    if not view.milestones or not view.milestone_dates:
        raise ChartOmitted("the offer has no milestones")
    dates = {d["id"]: d["end_date"] for d in view.milestone_dates}
    if any(m["id"] not in dates for m in view.milestones):
        raise ChartOmitted("the offer has no milestone dates")
    bars, begin = [], view.start_date
    for m in view.milestones:
        title = (m.get("label") or (m["titles"][0] if m["titles"] else ""))
        bars.append({"id": m["id"], "label": f"{m['id']} {title}".strip(), "begin": begin, "end": dates[m["id"]]})
        begin = dates[m["id"]]
    target = view.target_date
    if target:
        t = date.fromisoformat(target)
        if not (date.fromisoformat(view.start_date) <= t <= date.fromisoformat(view.row["end_date"]) + timedelta(days=180)):
            target = None
    return {
        "kind": "timeline", "title": "Milestones and estimated completion",
        "caption": "Each bar runs from the end of the previous milestone to that milestone's estimated completion.",
        "alt": f"Start {view.start_date}; " + "; ".join(f"{b['id']} ends {b['end']}" for b in bars)
               + f"; final completion {view.row['end_date']}.",
        "source": source_caption(), "width": WIDTH, "height": row_height("timeline", len(bars)),
        "start": view.start_date, "bars": bars, "final": view.row["end_date"], "target": target,
    }


def story_points_spec(view) -> dict:
    if view.bidding_methodology != "story_points":
        raise ChartOmitted("only story-point offers have a story-point chart")
    if not view.delivery_blocks:
        raise ChartOmitted("the story-point offer has no delivery blocks")
    blocks = []
    for block in view.delivery_blocks:
        points = float(Decimal(str(block["story_points"])))
        effort = float(Decimal(str(block["hours"])))
        blocks.append({
            "id": block["id"], "label": f"{block['id']} {block['title']}",
            "story_points": points, "hours": effort,
            "story_points_label": f"{_num(points)} SP", "hours_label": f"{_num(effort)} h",
        })
    if view.points_only:
        for block in blocks:
            del block["hours"], block["hours_label"]
        return {
            "kind": "story_points", "title": "How big each block of work is",
            "caption": "Story points measure the size of the work, not its hours.",
            "alt": "; ".join(f"{block['id']}: {block['story_points_label']}" for block in blocks) + ".",
            "source": source_caption(), "width": WIDTH, "height": 52 + 26 * len(blocks), "blocks": blocks,
        }
    return {
        "kind": "story_points", "title": "Story points and hours by delivery block",
        "caption": "Each delivery block shows its story-point estimate and the hours derived from its task-specific rates.",
        "alt": "; ".join(f"{block['id']}: {block['story_points_label']}, {block['hours_label']}" for block in blocks) + ".",
        "source": source_caption(), "width": WIDTH, "height": 82 + 42 * len(blocks), "blocks": blocks,
    }


def team_options_spec(view) -> dict:
    """One bar per team size: how long it takes and what it costs. The rows of the "Other team sizes" table, and no odds."""
    rows = [{**view.row, "chosen": True}, *view.alternatives]
    if len(rows) < 2:
        raise ChartOmitted("This estimate has one team size.")
    rows = [{"label": team(r["resources"], r["pace"]), "weeks": (date.fromisoformat(r["end_date"]) - date.fromisoformat(view.start_date)).days / 7, "price_label": money(r["fee"]),
             "chosen": bool(r.get("chosen"))} for r in sorted(rows, key=lambda r: (r["resources"], Decimal(str(r["pace"]))))]
    for row in rows:
        count = max(math.ceil(row["weeks"] - 1e-9), 1)
        row["weeks_label"] = f"{count} week{'' if count == 1 else 's'}"
    return {
        "kind": "team_options", "title": "Team size, time and price",
        "caption": "Each bar is one team size: how long the work takes and what it costs. The dark bar is this proposal.",
        "alt": "; ".join(f"{r['label']}: {r['weeks_label']}, {r['price_label']}{' (this proposal)' if r['chosen'] else ''}" for r in rows) + ".",
        "source": source_caption(), "width": WIDTH, "height": 60 + 34 * len(rows), "rows": rows,
    }


def engine_kinds_for(view) -> tuple[str, ...]:
    return ENGINE_KINDS + (("story_points",) if view.bidding_methodology == "story_points" else ())


def _num(value: float) -> str:
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.1f}"


def _short(text: str, limit: int) -> str:
    return _clip(text, limit)


def _title_label(label: str) -> str:
    return re.sub(r"^\s*(?:M?\d+|[A-Z])[.):]\s+", "", label)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _check_phases(schedule: EngagementSchedule) -> None:
    if is_trivial_for_charts(schedule):
        raise ChartOmitted("the engagement has too few milestones to chart")


def phases_spec(schedule: EngagementSchedule) -> dict:
    _check_phases(schedule)
    final = max(range(len(schedule.phases)), key=lambda i: (schedule.phases[i].end, i))
    bars = [{"id": p.id, "label": p.label, "begin": round(p.begin, 2), "end": round(p.end, 2), "hours": p.hours,
             "hours_label": pricing_hours(schedule, p.hours), "weeks_label": f"{_num(round(p.end - p.begin, 1))}w",
             "final": i == final} for i, p in enumerate(schedule.phases)]
    largest = max(schedule.phases, key=lambda p: p.hours)
    begins = f" Week 1 starts on {day(schedule.start_date.isoformat())}." if schedule.start_date else ""
    return {
        "kind": "phases", "title": "Milestones over time",
        "caption": (PLANNED_CAPTION if schedule.phase_basis == "planned" else DERIVED_CAPTION) + begins,
        "alt": (f"{_plural(len(bars), 'milestone')} over {weeks_text(weeks_shown(schedule))}; {_title_label(largest.id)} is the largest at "
                f"{_num(largest.hours)} hours."),
        "source": source_caption(), "width": WIDTH, "height": row_height("phases", len(bars)),
        "axis": "weeks", "total_weeks": round(schedule.timeline_weeks, 1), "bars": bars,
        "bands": [{"start": round(b.start_week, 2), "end": round(b.end_week, 2), "label": b.label} for b in schedule.bands],
    }


def hours_spec(schedule: EngagementSchedule) -> dict:
    _check_phases(schedule)
    bars = [{"id": p.id, "label": p.label, "hours": p.hours, "hours_label": pricing_hours(schedule, p.hours)}
            for p in schedule.phases]
    largest = max(schedule.phases, key=lambda p: p.hours)
    return {
        "kind": "hours", "title": "Estimated hours by milestone",
        "caption": "Hours of effort planned for each milestone.",
        "alt": (f"{_plural(len(bars), 'milestone')} totalling {_num(schedule.total_hours)} hours; "
                f"{_title_label(largest.id)} is the largest at {_num(largest.hours)} hours."),
        "source": source_caption(), "width": WIDTH, "height": row_height("hours", len(bars)), "bars": bars,
    }


def _weekly_points(schedule: EngagementSchedule) -> list[dict]:
    """Weekly Upwork billing grouped into months of WEEKS_PER_MONTH weeks: a week belongs to the month its end falls in."""
    groups: dict[int, list] = {}
    for invoice in schedule.invoices:
        groups.setdefault(max(math.ceil(invoice.week / WEEKS_PER_MONTH - 1e-9), 1), []).append(invoice)
    points = []
    for month, invoices in groups.items():
        first, last = math.ceil(invoices[0].week), math.ceil(invoices[-1].week)
        amount = round(sum(_cents(i.amount) for i in invoices)) / 100
        points.append({"label": f"Month {month}", "week": round(invoices[-1].week, 2),
                       "date": None, "amount": amount, "cumulative": invoices[-1].cumulative,
                       "amount_label": _invoice_money(schedule, amount),
                       "when_label": f"Weeks {first}–{last}" if first != last else f"Week {last}",
                       "trigger": _plural(len(invoices), "weekly billing")})
    return points


def _weekly_investment_spec(schedule: EngagementSchedule, height: int) -> dict:
    points = _weekly_points(schedule)
    for point, share in zip(points, _shares([p["amount"] for p in points])):
        point["share"] = share
    total_label = _price(schedule, schedule.total_price)
    largest = max(points, key=lambda p: p["amount"])
    return {
        "kind": "investment", "caption": WEEKLY_INVESTMENT_CAPTION, "holdback": False,
        "title": WEEKLY_PAYMENT_TITLE.format(n=len(schedule.invoices), months=len(points), pct=largest["share"]),
        "alt": (f"{_plural(len(schedule.invoices), 'weekly billing')} totalling {total_label} over "
                f"{_plural(len(points), 'month')}, the first month {points[0]['amount_label']} and the last {points[-1]['amount_label']}."),
        "source": source_caption(), "width": WIDTH, "height": height, "axis": "weeks", "total": schedule.total_price,
        "total_label": total_label, "points": points,
        "total_weeks": round(max(schedule.timeline_weeks, schedule.invoices[-1].week), 2),
    }


def investment_spec(schedule: EngagementSchedule, *, height: int = 300) -> dict:
    if len(schedule.invoices) < 2:
        raise ChartOmitted("the payment schedule has a single invoice")
    if schedule.terms is not None and schedule.terms.type == "upwork_hourly" and schedule.basis == "model":
        return _weekly_investment_spec(schedule, height)
    dated = schedule.start_date is not None  # without a start date weeks print
    if dated and any(i.date is None for i in schedule.invoices):
        raise ChartOmitted("the payment schedule has no dates")
    # The glance table offers this collapse; the chart uses it only above eight monthly invoices.
    hidden = _hidden_months(schedule) if sum(i.label.startswith(("Month ", "Invoice ")) for i in schedule.invoices) > 8 else []
    points = []
    for index, invoice in enumerate(schedule.invoices):
        if index in hidden and index != hidden[0]:
            continue
        collapsed = bool(hidden) and index == hidden[0]
        last_hidden = schedule.invoices[hidden[-1]] if collapsed else invoice
        before = schedule.invoices[index - 1].cumulative if index else 0
        amount = (_cents(last_hidden.cumulative) - _cents(before)) / 100 if collapsed else invoice.amount
        more = "invoices" if invoice.label.startswith("Invoice ") else "monthly invoices"
        label = f"{len(hidden)} more {more}" if collapsed else invoice.label
        points.append({"label": label, "week": round(invoice.week, 2), "date": invoice.date.isoformat() if invoice.date else None,
                       "amount": amount, "cumulative": last_hidden.cumulative, "amount_label": _invoice_money(schedule, amount),
                       "when_label": "…" if collapsed else _when(schedule, invoice),
                       "trigger": label if collapsed else _invoice_label(invoice)})
    for point, share in zip(points, _shares([p["amount"] for p in points])):
        point["share"] = share
    first, last = points[0], points[-1]
    total_label = _price(schedule, schedule.total_price)
    holdback = last["label"] in INVESTMENT_TITLE_HOLDBACKS or last["label"].endswith(" balance")
    if holdback:
        trigger = {"Final": "the final invoice", "Substantial completion": "substantial completion"}.get(
            last["label"], f"the {_title_label(last['label'])}")
        title = PAYMENT_HOLDBACK_TITLE.format(pct=last["share"], trigger=trigger)
    else:
        largest = max(points, key=lambda p: p["amount"])
        title = PAYMENT_TITLE.format(n=len(schedule.invoices), label=_title_label(largest["label"]), pct=largest["share"])
    spec = {
        "kind": "investment", "title": title, "caption": GROUPED_INVESTMENT_CAPTION if hidden else INVESTMENT_CAPTION,
        "alt": (f"{_plural(len(schedule.invoices), 'invoice')} totalling {total_label}, the first of "
                f"{first['amount_label']} and the last of {last['amount_label']}."),
        "source": source_caption(), "width": WIDTH, "height": height, "holdback": holdback,
        "axis": "dates" if dated else "weeks", "total": schedule.total_price, "total_label": total_label, "points": points,
        "total_weeks": round(max(schedule.timeline_weeks, schedule.invoices[-1].week), 2),
    }
    if dated:
        spec["start"] = schedule.start_date.isoformat()
    return spec


# --- the layout kit's kinds (the catalog page's drawings): specs from the kit's rows or the bound schedule -------------------------

def _shares(prices: list[float]) -> list[int]:
    """Whole percents by largest remainder (integer cents, ties in document order), so they add up to exactly 100."""
    cents = [round(p * 100) for p in prices]
    total = sum(cents)
    shares = [c * 100 // total for c in cents]
    order = sorted(range(len(cents)), key=lambda i: (-(cents[i] * 100 % total), i))
    for i in order[: 100 - sum(shares)]:
        shares[i] += 1
    return shares


def stacked_spec(schedule: EngagementSchedule, *, height: int = STACKED_HEIGHT) -> dict:
    """The page's pricing bar: one stacked bar of the milestones' prices (a numeric kind: the amounts are the bound schedule's)."""
    if schedule.prices_hidden:
        raise ChartOmitted("the proposal does not show prices")
    priced = [p for p in schedule.phases if p.price > 0]
    if len(priced) < 3:
        raise ChartOmitted("the engagement has too few milestones for a breakdown")
    if abs(sum(p.price for p in priced) - schedule.total_price) > 0.005:
        raise ChartOmitted("the milestone amounts do not add up to the total")
    parts = [{"id": p.id, "label": p.label, "price": p.price} for p in priced]
    if len(parts) > MAX_PARTS:  # keep the largest MAX_PARTS - 1 in document order, merge the rest
        keep = set(sorted(range(len(parts)), key=lambda i: (-parts[i]["price"], i))[: MAX_PARTS - 1])
        rest = [p for i, p in enumerate(parts) if i not in keep]
        parts = [p for i, p in enumerate(parts) if i in keep] + [{"id": "other", "label": "Other milestones",
                                                                  "price": sum(p["price"] for p in rest)}]
    for part, share in zip(parts, _shares([p["price"] for p in parts])):
        part["share"], part["price_label"] = share, _price(schedule, part["price"])
    largest = max(parts, key=lambda p: p["share"])
    top = [p for p in parts if p["share"] == largest["share"]]
    total_label = _price(schedule, schedule.total_price)
    pct = largest["share"]
    names = [_title_label(p["label"]) for p in top]
    if len(top) == 1:
        title = STACKED_TITLE.format(largest=names[0], pct=pct, total=total_label)
        leader = f"{names[0]} is the largest at {pct}%, {largest['price_label']}"
    else:
        if len(top) == 2:
            title = TIE_TITLE.format(a=names[0], b=names[1], pct=pct, total=total_label)
            subject = f"{names[0]} and {names[1]}"
        else:
            title = MANY_TIE_TITLE.format(n=len(top), pct=pct, total=total_label)
            subject = f"{len(top)} milestones"
        leader = f"{subject} are the largest at {pct}% each"
        # A rounded-share tie is not necessarily a dollar tie (F7).
        if len({p["price_label"] for p in top}) == 1:
            leader += f", {largest['price_label']} each"
    return {
        "kind": "pricing_bar",
        "title": title,
        "caption": "Each segment is a milestone's share of the total investment.",
        "alt": f"{_plural(len(parts), 'part')} of the {total_label} investment; {leader}.",
        "source": source_caption(), "width": WIDTH, "height": height,
        "total": schedule.total_price, "total_label": total_label, "parts": parts,
    }


def kpi_spec(pairs: list[dict], assumption: str) -> dict:
    """The page's before/after bars: 2 or 3 measures with the assumption line under them. Never money saved or ROI."""
    if len(pairs) < 2:
        raise ChartOmitted("fewer than two measures")
    if len(pairs) > MAX_KPI_PAIRS:
        raise ChartOmitted("more than three measures")
    if not assumption or not assumption.strip():
        raise ChartOmitted("the assumption line is missing")
    if any(KPI_FORBIDDEN.search(f"{p['metric']} {p['unit']}") for p in pairs):
        raise ChartOmitted("KPI bars never show money saved or ROI")
    bars = [{"label": p["metric"], "current": p["current"], "target": p["target"],
             "current_label": f"{_num(p['current'])} {p['unit']}", "target_label": f"{_num(p['target'])} {p['unit']}"} for p in pairs]
    first = pairs[0]
    return {
        "kind": "kpi_before_after",
        "title": KPI_TITLE.format(metric=first["metric"], current=_num(first["current"]), target=_num(first["target"]), unit=first["unit"]),
        "caption": "Each pair shows the measure today and the target this engagement works toward.",
        "alt": (f"{_plural(len(bars), 'measure')} today and at target; {bars[0]['label']} moves from {bars[0]['current_label']} "
                f"to {bars[0]['target_label']}. Assumption: {assumption.strip()}"),
        "source": source_caption(), "width": WIDTH, "height": row_height("kpi_before_after", len(bars)),
        "assumption": assumption.strip(), "bars": bars,
    }


def riskmap_spec(risks: list[dict]) -> dict:
    """The page's 3 x 3 heat map: one dot per risk at its likelihood (x) and impact (y)."""
    if len(risks) < MIN_RISKS:
        raise ChartOmitted("fewer than five risks")
    if len(risks) > MAX_RISKS:
        raise ChartOmitted("more than nine risks")
    if any(r.get("likelihood") not in LEVELS or r.get("impact") not in LEVELS for r in risks):
        raise ChartOmitted("a risk has no rating")
    points = [{"label": r["risk"], "x": LEVELS.index(r["likelihood"]), "y": LEVELS.index(r["impact"])} for r in risks]
    hot = sum(1 for p in points if p["x"] == p["y"] == 2)
    return {
        "kind": "risk_heatmap", "title": RISKMAP_TITLE.format(hot=hot, n=len(points)),
        "caption": "Likelihood runs left to right, impact bottom to top; each dot is one risk.",
        "alt": f"{len(points)} risks rated for likelihood and impact; {hot} in the high-likelihood, high-impact corner.",
        "source": source_caption(), "width": WIDTH, "height": RISKMAP_HEIGHT, "levels": list(LEVELS), "points": points,
    }


def phase_gate_spec(rows: list[dict]) -> dict:
    """The page's phase-gate chevrons: three to six phases, each with its exit criteria and the gate that closes it."""
    if len(rows) < 3:
        raise ChartOmitted("fewer than three phases")
    if len(rows) > 6:
        raise ChartOmitted("more than six phases")
    if any(len(r.get("exit_criteria") or []) < 2 for r in rows):
        raise ChartOmitted("a phase has fewer than two exit criteria")
    phases = [{"label": _short(r["phase"], 30), "weeks": r.get("weeks"), "criteria": [_short(c, 60) for c in r["exit_criteria"]][:4],
               "gate": _short(r.get("gate") or "Gate", 30)} for r in rows]
    return {
        "kind": "phase_gate", "title": PHASE_GATE_TITLE.format(n=len(phases)),
        "caption": "Each phase closes at a gate; the criteria under it are what the client signs off.",
        "alt": f"{_plural(len(phases), 'phase')}, each closing at a gate: " + "; ".join(f"{p['label']} ends at {p['gate']}" for p in phases) + ".",
        "source": source_caption(), "width": WIDTH, "height": PHASE_GATE_HEIGHT, "phases": phases,
    }


def milestone_spec(schedule: EngagementSchedule) -> dict:
    """The page's milestone timeline: each milestone at its estimated completion week (a numeric kind, from the bound schedule)."""
    _check_phases(schedule)
    if len(schedule.phases) < 3:
        raise ChartOmitted("fewer than three milestones")
    phases = sorted(schedule.phases, key=lambda phase: (phase.end, phase.begin))
    last = phases[-1]
    points = [{"id": p.id, "label": p.label, "week": round(p.end, 1), "key": p is last} for p in phases]
    weeks = round(schedule.timeline_weeks, 1)
    return {
        "kind": "milestone",
        "title": MILESTONE_TITLE.format(n=len(points), start=_title_label(points[0]["label"]), end=_title_label(points[-1]["label"]), weeks=weeks_text(weeks_shown(schedule))),
        "caption": "Each dot is a milestone at its estimated completion week.",
        "alt": (f"{_plural(len(points), 'milestone')} from {_title_label(points[0]['label'])} to {_title_label(points[-1]['label'])} over {weeks_text(weeks_shown(schedule))}."),
        "source": source_caption(), "width": WIDTH, "height": MILESTONE_HEIGHT, "weeks": weeks, "points": points,
    }
