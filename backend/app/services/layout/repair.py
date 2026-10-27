"""The repair planner of the layout pass (spec §5.3): which holes of a measured render get which repair.

One repair per hole per render, holes served largest free fraction first (find_holes' order). This module holds the first
two rungs: the glance fit (the glance page itself, never packing) and rung 1, move up (the next section packs onto the hole
page when its measured height fits the free space). The kit rungs (chart, tightened, filler, pull line) are added behind the
same plan_repairs signature. Pure functions of a measure and the overrides in force: nothing is rendered here."""

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from app.services.engagement import GLANCE_HEADING
from app.services.layout.holes import Hole, Limits, find_holes
from app.services.layout.measure import PAGE_BODY_BOTTOM_IN, PAGE_BODY_TOP_IN, LayoutMeasure
from app.services.layout.overrides import LayoutOverrides
from app.services.layout.report import Declined, Rung  # noqa: F401  (Rung is re-exported: repair.Rung)

if TYPE_CHECKING:
    from app.services.layout.kit import LayoutKit

OVERVIEW_HEADING = "Overview & Objectives"
COMPACT_GAP_IN = 0.16  # the .section.compact top margin (design_tokens.py): a section packed under another starts this far below it
BODY_IN = PAGE_BODY_BOTTOM_IN - PAGE_BODY_TOP_IN  # 9.40: the body height a fill or a section height is a fraction of
GLANCE_FIT_STEPS = {1: "out-of-scope pointer", 2: "compact spacing", 3: "lower chart cap"}  # spec §5.3a, cumulative


@dataclass(frozen=True)
class Repair:
    hole: Hole
    rung: Rung
    detail: str
    wording: str | None  # the client-facing wording the repair places (None: it places none)
    kind: str | None  # the chart or table kind it places


@dataclass
class PassState:
    """What the pass has spent so far; seeded from the document's own charts, grown by the kit rungs."""

    used_kinds: set[str]
    added_per_section: dict[str, int]
    tightened: int
    fillers: int
    charts_total: int


def effective_compact(measure: LayoutMeasure) -> set[str]:
    """The sections the render packed under another one, read off the pages as printed (a section that is not the first on
    the page it appears on). Setting compact_headings replaces the renderer's own page-unit estimate, so a plan that packs
    one more section starts from this set and keeps the packing the estimate already made."""
    return {section for page in measure.pages for section in page.sections[1:]}


@dataclass(frozen=True)
class _Follower:
    """The section after a hole's section, and whether it is a candidate to move up onto the hole's page."""

    heading: str | None  # None: no section follows (the glance and Overview never move up, so they count as none)
    height: float = 0.0  # a page-body fraction, from its first line to its last
    problem: str | None = None  # why it cannot move up (it already packs, or runs more than a page); None: it can


def _follower(measure: LayoutMeasure, hole: Hole) -> _Follower:
    ends = list(measure.sections)
    index = next((k for k, end in enumerate(ends) if end.heading == hole.section), None)
    if index is None or index + 1 >= len(ends) or ends[index + 1].heading in (GLANCE_HEADING, OVERVIEW_HEADING):
        return _Follower(None)
    nxt = ends[index + 1]
    # The page after the hole's, looked up by its number: the tuple is indexed from the first measured page (3 in a hand-built
    # measure, 1 in a real document).
    following = next((page for page in measure.pages if page.page == hole.page + 1), None)
    height = (nxt.y_in - PAGE_BODY_TOP_IN) / BODY_IN
    if following is None or not following.sections or following.sections[0] != nxt.heading:
        return _Follower(nxt.heading, height, "already packs")  # it does not start a page
    if nxt.page != hole.page + 1:
        return _Follower(nxt.heading, height, "runs more than a page")
    return _Follower(nxt.heading, height)


def _next_section(measure: LayoutMeasure, hole: Hole) -> tuple[str | None, float]:
    """(the section that could move up onto the hole's page, its height as a fraction of the page body), or (None, 0.0)."""
    follower = _follower(measure, hole)
    if follower.heading is None or follower.problem is not None:
        return None, 0.0
    return follower.heading, follower.height


def _fits(height: float, hole: Hole) -> bool:
    return height + COMPACT_GAP_IN / BODY_IN <= hole.free


def _out_of_scope_bullets(glance_text: str | None) -> int | None:
    """How many bullets the glance prints under its Out of scope label (up to the next run-in label, as the renderer reads
    the block); None when the glance text is not available."""
    if glance_text is None:
        return None
    count, inside = 0, False
    for line in glance_text.splitlines():
        label = re.fullmatch(r"\*\*(.+?)\*\*", line.strip())
        if label:
            inside = label.group(1) == "Out of scope"
        elif inside and re.match(r"^\s*(?:[-*]|\d+\.)\s+", line):
            count += 1
    return count


def _next_glance_level(level: int, section_texts: dict[str, str]) -> int:
    """The glance fit's next step: one level up, except that level 1 is skipped when it cannot gain. With at most one Out of
    scope bullet the pointer line is as tall as that bullet; a render spent there is one the four-render cap may not spare.
    Level 2 includes level 1's effect, so nothing is lost by starting there. Without the glance text there is nothing to count."""
    step = level + 1
    if step == 1:
        bullets = _out_of_scope_bullets(section_texts.get(GLANCE_HEADING))
        if bullets is not None and bullets <= 1:
            step = 2
    return step


def plan_repairs(measure: LayoutMeasure, kit: "LayoutKit | None", *, draft_raw: dict, section_texts: dict[str, str],
                 include_charts: bool, limits: Limits, seed: int, state: PassState,
                 overrides: LayoutOverrides) -> tuple[LayoutOverrides, list[Repair], list[Declined]]:
    """The next render's overrides, the repairs they carry (one per hole at most) and the candidates declined on the way. A
    copy of `overrides` is changed, never the one passed in; with nothing to repair the copy equals it and the list is empty,
    which is how the loop knows it has reached a fixed point."""
    new = replace(overrides, compact_headings=None if overrides.compact_headings is None else set(overrides.compact_headings),
                  inserts=list(overrides.inserts), replaces=list(overrides.replaces),
                  remove_spans={heading: list(spans) for heading, spans in overrides.remove_spans.items()})
    repairs: list[Repair] = []
    declined: list[Declined] = []
    for hole in find_holes(measure, limits):
        if hole.section == GLANCE_HEADING:  # the glance fit, never packing (spec §5.3a)
            if hole.origin == "spill" and new.glance_fit_level < 3:
                new.glance_fit_level = _next_glance_level(new.glance_fit_level, section_texts)
                repairs.append(Repair(hole, "glance_fit", f"level {new.glance_fit_level}: {GLANCE_FIT_STEPS[new.glance_fit_level]}", None, None))
            continue
        nxt, height = _next_section(measure, hole)  # rung 1: move up
        if nxt is not None and _fits(height, hole) and nxt not in (new.compact_headings or ()):
            # Read the plan's own set, not the input: two movers in one plan add up.
            new.compact_headings = effective_compact(measure) | (new.compact_headings or set()) | {nxt}
            repairs.append(Repair(hole, "move_up", f"{nxt} ({height:.2f} of a page) moves up onto page {hole.page}", None, None))
            continue
        # The kit rungs (chart, tightened, filler, pull_line) are added here, behind the same signature.
    return new, repairs, declined
