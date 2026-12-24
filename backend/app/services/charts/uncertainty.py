"""The cone of uncertainty (17-15 section 2): how far the hours could end up above or below what we expect, wider with
every milestone further ahead. Every width is a figure of the range; nothing is stretched to look like a cone."""
import math

from app.services.charts.data import WIDTH, source_caption
from app.services.engine_pricing_render import join_words

TITLE = "The further ahead we look, the more the hours can move"
PUBLISHED_SOURCE = "End range from S. McConnell, Construx Software, 2010"
LEFT, RIGHT = 52, WIDTH - 122  # the drawing's plot edges
CHAR_PX = 6.4  # a careful letter width at 11 px


def _wrap(label: str, width: float) -> list[str] | None:
    """The label on at most two lines of this width; None when it does not fit."""
    lines, limit = [""], int(width / CHAR_PX)
    for word in label.split():
        joined = f"{lines[-1]} {word}".strip()
        if len(joined) <= limit:
            lines[-1] = joined
        elif len(word) <= limit and lines[-1]:
            lines.append(word)
        else:
            return None
    return lines if len(lines) <= 2 else None


def _names(labels: list[str], places: list[float], weeks: bool) -> list[list[str]] | None:
    """The names under the axis, or None when they need a list below it."""
    if len(labels) > 5:
        return None
    out = []
    for i, label in enumerate(labels):
        before = places[i] - (places[i - 1] if i else LEFT + 10)
        after = places[i + 1] - places[i] if i + 1 < len(places) else 2 * (WIDTH - RIGHT)
        width = min(before, after) - 6
        lines = _wrap(label, width) if width >= (7 * CHAR_PX if weeks else 1) else None
        if lines is None:
            return None
        out.append(lines)
    return out


def _whole(value: float, small: bool) -> float:
    return math.floor(value * 10 + 0.5) / 10 if small else math.floor(value + 0.5)


def _caption(found: dict, low: str, likely: str, high: str) -> str:
    unit, basis = found["unit"], found["basis"]
    if basis == "each":
        text = (f"Each {unit} has its own low and high. Together they come to between {low} and {high} hours. The top edge would need "
                f"every {unit} to go over; the bottom edge, every one to go under.")
    elif basis == "whole":
        text = (f"Our range for the whole job is {low} to {high} hours. We did not set one for each {unit}, so the dashed part shares "
                "it out by hours.")
    elif basis == "published":
        text = ("Even skilled estimates of software work at this stage can be off by about a third below to half above, and sometimes "
                f"more. We applied that published range to our {likely} hours, which gives {low} to {high}.")
    else:
        text = (f"We ran {found['trials']:,} trials on our own low, likely and high figures. The line is the middle result. The band "
                f"holds the middle 8 in 10 results, between {low} and {high} hours at the end.")
    if found.get("with_ai"):
        text += f" This counts on working with AI for {join_words(found['with_ai'])}."
    return text


def spec(found: dict) -> dict:
    """The drawing of a checked range (ranges.for_proposal). Picture, caption and alternative text use the same rounded figures."""
    unit, rows = found["unit"], found["steps"]
    small = float(rows[-1]["likely"]) < 20
    steps = [{"label": r["label"], "week": None if r.get("week") is None else float(r["week"]),
              **{key: _whole(float(r[key]), small) for key in ("low", "likely", "high")}} for r in rows]
    ends = [s["week"] for s in steps]
    weeks = None not in ends and ends[0] > 0 and all(a < b for a, b in zip(ends, ends[1:]))
    if not weeks:
        steps = [{**s, "week": None} for s in steps]
    places = [LEFT + (RIGHT - LEFT) * (s["week"] / ends[-1] if weeks else (i + 1) / len(steps)) for i, s in enumerate(steps)]
    names = _names([s["label"] for s in steps], places, weeks)
    for step, lines in zip(steps, names or [None] * len(steps)):
        step["lines"] = lines or []
    notes = [f"Hours above or below what we expect, by the end of each {unit}."]
    if found["basis"] in ("whole", "published"):
        notes.append("One range for the whole job. The dashed part is only a guide.")
    if found.get("priced"):
        notes.append("The price stays the same if this takes longer.")
    room = 26 + 15 * math.ceil(len(steps) / 2) if names is None else 14 + 13 * max(len(n) for n in names) + (13 if weeks else 0)

    def say(value: float) -> str:
        return f"{value:,.1f}".removesuffix(".0") if small else f"{value:,.0f}"

    last = steps[-1]
    alt = notes[0] + " " + "; ".join(
        f"{s['label']}{f', week {math.ceil(s['week'] - 1e-9)}' if weeks else ''}: {say(s['likely'])} hours expected, "
        f"{say(s['likely'] - s['low'])} less to {say(s['high'] - s['likely'])} more" for s in steps) + "."
    source = source_caption()
    return {"kind": "uncertainty_cone", "basis": found["basis"], "title": TITLE, "width": WIDTH, "height": 246 + 14 * len(notes) + room,
            "weeks": weeks, "names": "list" if names is None else "under", "notes": notes, "steps": steps,
            "middle": "middle result" if found["basis"] == "trials" else "expected",
            "caption": _caption(found, say(last["low"]), say(last["likely"]), say(last["high"])),
            "alt": " ".join([alt, *notes[1:]]),
            "source": f"{source}. {PUBLISHED_SOURCE}" if found["basis"] == "published" else source}
