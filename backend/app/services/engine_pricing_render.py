"""Client-facing markdown for an engine offer (WS3c). Pure: OfferView in, markdown out."""

import math
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

OTHER_TEAMS = "Other team sizes."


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
    if resources == 1 and Decimal(pace) > 40:  # only a firm's own hours a week go above what one person works
        return f"Our team at {Decimal(pace).normalize():f} hours/week"
    people = "1 specialist" if resources == 1 else f"{resources} specialists"
    return f"{people} at {Decimal(pace).normalize():f} hours/week"


ACTIVITY_WORDS = {"plan": "planning", "specify": "specification", "design": "design", "build": "build", "test": "testing",
                  "implement": "implementation"}


def join_words(words: list[str]) -> str:
    """"a", "a and b", "a, b and c"."""
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def activity_words(activities: str) -> str:
    """A plan part's activity key ("plan+specify+design") in client words ("planning, specification and design")."""
    return join_words([ACTIVITY_WORDS[a] for a in activities.split("+")])


def parts_text(milestone: dict) -> str:
    """What a milestone delivers, from its plan parts. A milestone without parts lists its requirement titles (today)."""
    parts = milestone.get("parts")
    if not parts:
        return "; ".join(milestone["titles"])
    titles = dict(zip(milestone["r_ids"], milestone["titles"]))
    phrases = []
    for part in parts:
        names = [titles.get(r, r) for r in part["r_ids"]]
        named = "; ".join(names) if len(names) <= 3 else f"{len(names)} requirements"
        if part["activities"] == "all":
            phrases.append(named if len(names) <= 3 else f"{named} (all work)")
        else:
            phrases.append(f"{activity_words(part['activities'])} of {named}")
    return "; ".join(phrases)


def parts_detail(milestone: dict) -> str:
    """What a milestone delivers, for the writer: every part with all its requirement titles ("all work for: A; B" or
    "planning and design only for: A; B"), parts joined by " | ". One wording for the describe_milestones prompt and the
    facts block. A milestone without parts lists its requirement titles (today)."""
    parts = milestone.get("parts")
    if not parts:
        return parts_text(milestone)
    titles = dict(zip(milestone["r_ids"], milestone["titles"]))
    phrases = []
    for part in parts:
        what = "all work" if part["activities"] == "all" else f"{activity_words(part['activities'])} only"
        phrases.append(f"{what} for: " + "; ".join(titles.get(r, r) for r in part["r_ids"]))
    return " | ".join(phrases)


def milestone_summary(milestone: dict) -> str:
    """Plain client words for a milestone: its label (when it has one), then what it delivers."""
    text = parts_text(milestone)
    return f"{milestone['label']}: {text}" if milestone.get("label") else text


def end_sentence(text: str) -> str:
    """text with a full stop at the end, unless it already ends a sentence."""
    text = text.rstrip()
    return text if text.endswith((".", "!", "?")) else f"{text}."


def _plain(text: str) -> str:
    """Wording as a reader compares it: whitespace collapsed, case ignored."""
    return " ".join(text.split()).casefold()


def _with_note(text: str, milestone: dict) -> str:
    """The owner's note ends the text as its own sentence, so a condition such as "only after a go decision" survives
    writer wording; text that already carries the note (ignoring case, spacing and the note's closing full stop) keeps it once."""
    note = (milestone.get("note") or "").strip()
    if not note:
        return text
    carried = _plain(note).rstrip(". ")
    if carried and (any(_plain(s).rstrip(". ") == carried for s in re.split(r"(?<=[.!?])\s+", text))
                    or (len(carried.split()) >= 4 and re.search(r"(?<!\w)" + re.escape(carried) + r"(?!\w)", _plain(text)))):
        return text
    return f"{end_sentence(text)} {note}"


def _story_points(value) -> str:
    number = Decimal(str(value))
    return f"{number.normalize():f}"


def _acceptance_detail(criteria: list[dict]) -> str:
    return " ".join(
        f"{criterion['id']}: {criterion['statement']} Verification: {criterion['verification']}."
        for criterion in criteria
    )


def _jira_scope(view, milestone: dict) -> str | None:
    """What a milestone with no written description says: its plan's tasks. A firm's client reads their titles only; the
    points and hours of each task are the firm's own figures. The internal workspace prints them all."""
    package_ids = set(milestone["r_ids"])
    blocks = [block for block in view.delivery_blocks or [] if block["package_id"] in package_ids]
    if not blocks:
        return None
    if view.firm:
        return "; ".join(task["title"].strip().rstrip(".") for block in blocks for task in block["tasks"])
    detail = []
    for block in blocks:
        tasks = []
        for task in block["tasks"]:
            tasks.append(
                f"{task['id']} {task['title']} ({_story_points(task['story_points'])} story points, "
                f"{hours(task['hours'])} hours). Acceptance: {_acceptance_detail(task['acceptance_criteria'])}"
            )
        detail.append(
            f"{block['id']} {block['title']} ({_story_points(block['story_points'])} story points, "
            f"{hours(block['hours'])} hours). Block acceptance: {_acceptance_detail(block['acceptance_criteria'])} "
            f"Tasks: {' '.join(tasks)}"
        )
    return " ".join(detail)


def _scope(view, scope: dict, milestone: dict) -> str:
    text = ((scope or {}).get(milestone["id"]) or "").strip()
    if not text:
        jira_scope = _jira_scope(view, milestone)
        text = jira_scope or milestone_summary(milestone)
        if milestone.get("parts") and not jira_scope:
            text = text[:1].upper() + text[1:]
    return _with_note(text, milestone)


def milestone_table(view, scope) -> str:
    lines = ["| Milestone | Scope | Hours | Amount |", "| --- | --- | ---: | ---: |"]
    for m in view.milestones:
        lines.append(f"| {m['id']} | {_cell(_scope(view, scope, m))} | {hours(m['hours'])} | {money(view.row['milestone_amounts'][m['id']])} |")
    selected = view.hours[f"P{view.priced_percentile}"]
    lines.append(f"| Total | | {hours(selected)} | {money(view.row['fee'])} |")
    return "\n".join(lines)


def pricing_summary(view, terms_text: str) -> str:
    row = view.row
    lines = ["| Pricing Summary | Detail |", "| --- | --- |", f"| Team | {team(row['resources'], row['pace'])} |",
             f"| Rate | {money(row['unit'])}/hour |"]
    if view.uses_premium:
        lines.append(f"| Rate for specialized items | {money(row['premium_unit'])}/hour |")
    effort = f"{hours(row['billed_hours'])} hours" + (" (includes team coordination)" if row["resources"] > 1 and view.approved_rate is None else "")
    lines += [f"| Billed effort | {effort} |", f"| Total price | {money(row['fee'])} |",
              f"| Estimated completion | {finish(view, row['end_date'])} |"]
    text = "\n".join(lines)
    return f"{text}\n\n{terms_text.strip()}" if terms_text and terms_text.strip() else text


def payment_schedule(view) -> str:
    lines = ["| Milestone | Advance (at start) | Balance (on acceptance) |", "| --- | ---: | ---: |"]
    lines += [f"| {i['milestone']} | {money(i['advance'])} | {money(i['balance'])} |" for i in view.row["invoices"]]
    return "\n".join(lines)


def _week(view, end_date: str) -> str:
    """ "Week 3": the week of the work in which this day falls, for a plan nobody gave a start date."""
    return f"Week {max(math.ceil((date.fromisoformat(end_date) - date.fromisoformat(view.start_date)).days / 7), 1)}"


def finish(view, end_date: str) -> str:
    return _week(view, end_date) if view.weeks_only else day(end_date)


def key_dates(view) -> str:
    if view.weeks_only:
        lines = ["| Milestone | Estimated completion |", "| --- | --- |"]
        lines += [f"| {d['id']} | {_week(view, d['end_date'])} (estimated) |" for d in view.milestone_dates]
        return "\n".join([*lines, "", "Weeks count from the start of the work."])
    lines = ["| Milestone | Estimated completion |", "| --- | --- |", f"| Start | {day(view.start_date)} |"]
    lines += [f"| {d['id']} | {day(d['end_date'])} (estimated) |" for d in view.milestone_dates]
    lines.append(f"| Final completion | {day(view.row['end_date'])} |")
    if view.target_date:
        lines += _target_rows(view)
    return "\n".join(lines)


def target_state(view) -> str | None:
    """The target-date state wording shared by the key-dates table and the glance page; None without a target date."""
    if not view.target_date:
        return None
    if bool(view.row.get("meets_target")):
        return "met"
    verdict = (view.target or {}).get("verdict")
    if verdict == "not_achievable":
        return "not achievable at any team size"
    if verdict == "not_met_offered":
        return "not met by any team size offered"
    return "not met at this team size"


def _target_rows(view) -> list[str]:
    """Target rows of the key-dates table; a run without target facts keeps today's single row."""
    row, target = view.row, view.target or {}
    met = bool(row.get("meets_target"))
    verdict = target.get("verdict")
    state = target_state(view)
    rows = [f"| Target date | {day(view.target_date)} ({state}) |"]
    if not met and verdict == "not_achievable":
        rows.append(f"| Longest dependency chain ends | about {day(target['chain_end'])} |")
    if not met and row.get("done_by_target_pct") is not None:
        rows.append(f"| Done by the target date | about {row['done_by_target_pct']}% of the priced scope |")
    return rows


def target_fact(view) -> str | None:
    """The target-date fact for the writer (WS6 spec A3); None for a run without target facts."""
    target, row = view.target, view.row
    if not target or not view.target_date:
        return None
    when, end = day(view.target_date), day(row["end_date"])
    share = row.get("done_by_target_pct")
    if row.get("meets_target"):
        return f"- The target date {when} is met at this team size."
    if target["verdict"] == "not_achievable":
        return (f"- A finish by {when} is not achievable at any team size: the longest dependency chain alone runs to about "
                f"{day(target['chain_end'])}. At this team size about {share}% of the priced scope is done by {when}; "
                f"estimated completion {end}.")
    if target["verdict"] == "not_met_offered":
        return (f"- No team size offered finishes by {when}; at this team size about {share}% of the priced scope is done by "
                f"then; estimated completion {end}.")
    return (f"- This team size finishes after {when}, with about {share}% of the priced scope done by then; "
            f"estimated completion {end}.")


def _alternatives_note(view) -> str:
    """A larger team finishes sooner only when the dates of every other team size say so: a chain of tasks that wait for
    each other does not get shorter with more people."""
    higher = view.approved_rate is None  # at an approved rate every row costs the same
    others = [r for r in view.alternatives if r["resources"] != view.row["resources"]]
    if others and all(r["end_date"] < view.row["end_date"] if r["resources"] > view.row["resources"] else r["end_date"] > view.row["end_date"]
                      for r in others):
        price = "a higher price because of the coordination it needs" if higher else "the same price"
        return f"{OTHER_TEAMS} A larger team finishes sooner at {price}."
    return f"{OTHER_TEAMS} A larger team costs more because of the coordination it needs." if higher else OTHER_TEAMS


def alternatives(view) -> str:
    if not view.alternatives or "teams" in view.hidden_notes:
        return ""
    lines = ["| Team | Price | Estimated completion |", "| --- | ---: | --- |"]
    lines += [f"| {team(r['resources'], r['pace'])} | {money(r['fee'])} | {finish(view, r['end_date'])} |" for r in view.alternatives]
    return _alternatives_note(view) + "\n\n" + "\n".join(lines)


def effort_range(view) -> str:
    """The hours the work is expected to take and the hours the price covers: the one text for Pricing, the cone's caption
    and its alternative text. It says how the hours were found only for a settled simulation."""
    expected, priced = hours(view.hours["P50"]), hours(view.hours[f"P{view.priced_percentile}"])
    sentences = [f"In our trials, half came in at or below {expected} hours." if view.simulated else
                 f"We expect about {expected} hours of work."]
    if priced != expected:
        sentences.append(f"The price covers {priced} hours.")
    if view.ai_work:
        sentences.append(f"This counts on working with AI for {join_words(view.ai_work)}.")
    return " ".join(sentences)


SCHEDULE_HEADING = "### Schedule and key dates"


MARKER_RE = re.compile(r"^<!-- chart:([a-z_]+) -->$")


def chart_marker(kind: str) -> str:
    return f"<!-- chart:{kind} -->"


def standard_pricing(view, scope, terms_text, charts=()) -> str:
    def mark(kind):
        return chart_marker(kind) if kind in charts else ""
    parts = [milestone_table(view, scope), mark("story_points"), pricing_summary(view, terms_text), payment_schedule(view),
             alternatives(view), mark("heatmap"), mark("team_options"), SCHEDULE_HEADING, key_dates(view), mark("timeline"), mark("phases"), "" if "hours" in view.hidden_notes else effort_range(view), mark("cone"), mark("uncertainty_cone")]
    return "\n\n".join(p for p in parts if p)


def contract_fees(view, scope, terms_text) -> str:
    return "\n\n".join([milestone_table(view, scope), pricing_summary(view, terms_text), payment_schedule(view)])


def contract_schedule(view) -> str:
    return key_dates(view)


def gov_content(view, terms_text, charts=()) -> str:
    def mark(kind):
        return chart_marker(kind) if kind in charts else ""
    parts = [mark("story_points"), pricing_summary(view, terms_text), payment_schedule(view), SCHEDULE_HEADING, key_dates(view),
             mark("timeline"), mark("phases"), alternatives(view), mark("heatmap"), mark("team_options"), "" if "hours" in view.hidden_notes else effort_range(view), mark("cone"), mark("uncertainty_cone")]
    return "\n\n".join(p for p in parts if p)


def gov_rows(view, scope, columns) -> list[dict]:
    """One row per milestone priced as a unit, so quantity x unit price = amount on every row. Without an approved rate the
    amounts carry the team coordination allowance and any specialized-item rate, which an hours x rate row would not tie
    to; at an approved rate they are hours x rate, shown as the same one-unit rows."""
    rows = []
    for m in view.milestones:
        amount = money(view.row["milestone_amounts"][m["id"]])
        rows.append(dict(zip(columns, [m["id"], _cell(_scope(view, scope, m)), "1 milestone", amount, amount,
                                       "Base scope", f"{hours(m['hours'])} estimated hours"])))
    return rows


def facts_block(view, terms_text) -> str:
    row = view.row
    from app.services.identity import vendor_text

    lines = [vendor_text("Controlling price facts (computed by Hoyack's estimating engine; use them exactly and never "
                         "change, round or recompute them):"),
             f"- Team: {team(row['resources'], row['pace'])} for {row.get('elapsed_weeks', row['weeks'])} weeks; estimated completion {finish(view, row['end_date'])}.",
             f"- Total price: {money(row['fee'])}. Do not state any other total, rate or hour figure."]
    fact = target_fact(view)
    if fact:
        lines.append(fact)
    lines.append("- Milestones:")
    for m in view.milestones:
        head = f"  - {m['id']}" + (f" — {m['label']}" if m.get("label") else "")
        lines.append(f"{head} ({hours(m['hours'])} hours, {money(row['milestone_amounts'][m['id']])}): " + _with_note(parts_detail(m), m))
    if terms_text:
        lines.append(f"- Payment terms: {terms_text.strip()}")
    lines.append("These facts replace the general pricing rules, the Pricing Model Expert guidance and any target budget above: "
                 "do not size or price the work and do not fit the scope to a budget.")
    lines.append(vendor_text("Hoyack inserts the pricing tables. Describe the work; in the Pricing section write only a "
                             "short introduction."))
    return "\n".join(lines)
