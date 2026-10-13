"""Client-facing markdown for an engine offer (WS3c). Pure: OfferView in, markdown out."""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

EFFORT_NOTE = ("Effort is estimated with a calibrated sizing method and an uncertainty range; "
               "the price is set at the 70th-percentile estimate.")
ALTERNATIVES_NOTE = "Other team sizes. A larger team finishes sooner at a higher price because of the coordination it needs."


def money(value) -> str:
    return f"${Decimal(str(value)):,.2f}"


def hours(value) -> str:
    return f"{Decimal(str(value)).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP):,}"


def day(value: str) -> str:
    d = date.fromisoformat(value)
    return f"{d:%B} {d.day}, {d.year}"


def _cell(text) -> str:
    return " ".join(str(text).replace("|", "/").split())


def team(resources: int, pace: str) -> str:
    people = "1 specialist" if resources == 1 else f"{resources} specialists"
    return f"{people} at {Decimal(pace).normalize():f} hours/week"


def _scope(view, scope: dict, milestone: dict) -> str:
    text = ((scope or {}).get(milestone["id"]) or "").strip()
    return text or "; ".join(milestone["titles"])


def milestone_table(view, scope) -> str:
    lines = ["| Milestone | Scope | Hours | Amount |", "| --- | --- | ---: | ---: |"]
    for m in view.milestones:
        lines.append(f"| {m['id']} | {_cell(_scope(view, scope, m))} | {hours(m['hours'])} | {money(view.row['milestone_amounts'][m['id']])} |")
    lines.append(f"| Total | | {hours(view.hours['P70'])} | {money(view.row['fee'])} |")
    return "\n".join(lines)


def pricing_summary(view, terms_text: str) -> str:
    row = view.row
    lines = ["| Pricing Summary | Detail |", "| --- | --- |", f"| Team | {team(row['resources'], row['pace'])} |",
             f"| Rate | {money(row['unit'])}/hour |"]
    if view.uses_premium:
        lines.append(f"| Rate for specialized items | {money(row['premium_unit'])}/hour |")
    effort = f"{hours(row['billed_hours'])} hours" + (" (includes team coordination)" if row["resources"] > 1 else "")
    lines += [f"| Billed effort | {effort} |", f"| Total price | {money(row['fee'])} |",
              f"| Estimated completion | {day(row['end_date'])} |"]
    text = "\n".join(lines)
    return f"{text}\n\n{terms_text.strip()}" if terms_text and terms_text.strip() else text


def payment_schedule(view) -> str:
    lines = ["| Milestone | Advance (at start) | Balance (on acceptance) |", "| --- | ---: | ---: |"]
    lines += [f"| {i['milestone']} | {money(i['advance'])} | {money(i['balance'])} |" for i in view.row["invoices"]]
    return "\n".join(lines)


def key_dates(view) -> str:
    lines = ["| Milestone | Estimated completion |", "| --- | --- |", f"| Start | {day(view.start_date)} |"]
    lines += [f"| {d['id']} | {day(d['end_date'])} (estimated) |" for d in view.milestone_dates]
    lines.append(f"| Final completion | {day(view.row['end_date'])} |")
    if view.target_date:
        state = "met" if view.row.get("meets_target") else "not met at this team size"
        lines.append(f"| Target date | {day(view.target_date)} ({state}) |")
    return "\n".join(lines)


def alternatives(view) -> str:
    if not view.alternatives:
        return ""
    lines = ["| Team | Price | Estimated completion |", "| --- | ---: | --- |"]
    lines += [f"| {team(r['resources'], r['pace'])} | {money(r['fee'])} | {day(r['end_date'])} |" for r in view.alternatives]
    return ALTERNATIVES_NOTE + "\n\n" + "\n".join(lines)


def effort_range(view) -> str:
    h = view.hours
    return (f"Estimated effort: {hours(h['P50'])} hours (50%), {hours(h['P70'])} hours (70%, priced), "
            f"{hours(h['P80'])} hours (80%). {EFFORT_NOTE}")


SCHEDULE_HEADING = "### Schedule and key dates"


MARKER_RE = re.compile(r"^<!-- chart:(heatmap|timeline|cone) -->$")


def chart_marker(kind: str) -> str:
    return f"<!-- chart:{kind} -->"


def standard_pricing(view, scope, terms_text, charts=()) -> str:
    def mark(kind):
        return chart_marker(kind) if kind in charts else ""
    parts = [milestone_table(view, scope), pricing_summary(view, terms_text), payment_schedule(view), alternatives(view),
             mark("heatmap"), SCHEDULE_HEADING, key_dates(view), mark("timeline"), effort_range(view), mark("cone")]
    return "\n\n".join(p for p in parts if p)


def contract_fees(view, scope, terms_text) -> str:
    return "\n\n".join([milestone_table(view, scope), pricing_summary(view, terms_text), payment_schedule(view)])


def contract_schedule(view) -> str:
    return key_dates(view)


def gov_content(view, terms_text, charts=()) -> str:
    def mark(kind):
        return chart_marker(kind) if kind in charts else ""
    parts = [pricing_summary(view, terms_text), payment_schedule(view), SCHEDULE_HEADING, key_dates(view), mark("timeline"),
             alternatives(view), mark("heatmap"), effort_range(view), mark("cone")]
    return "\n\n".join(p for p in parts if p)


def gov_rows(view, scope, columns) -> list[dict]:
    """One row per milestone priced as a unit, so quantity x unit price = amount on every row (the amounts carry the
    team coordination allowance and any specialized-item rate, which an hours x rate row would not tie to)."""
    rows = []
    for m in view.milestones:
        amount = money(view.row["milestone_amounts"][m["id"]])
        rows.append(dict(zip(columns, [m["id"], _cell(_scope(view, scope, m)), "1 milestone", amount, amount,
                                       "Base scope", f"{hours(m['hours'])} estimated hours"])))
    return rows


def facts_block(view, terms_text) -> str:
    row = view.row
    lines = ["Controlling price facts (computed by Hoyack's estimating engine; use them exactly and never change, round or recompute them):",
             f"- Team: {team(row['resources'], row['pace'])} for {row['weeks']} weeks; estimated completion {day(row['end_date'])}.",
             f"- Total price: {money(row['fee'])}. Do not state any other total, rate or hour figure.",
             "- Milestones:"]
    lines += [f"  - {m['id']} ({hours(m['hours'])} hours, {money(row['milestone_amounts'][m['id']])}): " + "; ".join(m["titles"])
              for m in view.milestones]
    if terms_text:
        lines.append(f"- Payment terms: {terms_text.strip()}")
    lines.append("These facts replace the general pricing rules, the Pricing Model Expert guidance and any target budget above: "
                 "do not size or price the work and do not fit the scope to a budget.")
    lines.append("Hoyack inserts the pricing tables. Describe the work; in the Pricing section write only a short introduction.")
    return "\n".join(lines)
