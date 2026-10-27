"""The layout pass (spec §5.3): the repair planner, and the loop that renders, measures and repairs until the document is as
full as it will get.

plan_repairs decides which holes of a measured render get which repair: one repair per hole per render, holes served largest
free fraction first (find_holes' order). It holds the first two rungs: the glance fit (the glance page itself, never packing)
and rung 1, move up (the next section packs onto the hole page when its measured height fits the free space); the kit rungs
(chart, tightened, filler, pull line) are added behind the same signature. run_layout_pass drives it over a render callable,
at most limits.max_renders renders, keeps the render with the fewest holes and writes the layout report. Neither renders
anything itself: the render callable does."""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from app.services.engagement import GLANCE_HEADING
from app.services.engine_pricing_render import MARKER_RE
from app.services.layout.holes import LIMITS, Hole, Limits, find_holes
from app.services.layout.measure import PAGE_BODY_BOTTOM_IN, PAGE_BODY_TOP_IN, LayoutMeasure
from app.services.layout.overrides import LayoutOverrides
from app.services.layout.report import Declined, KitState, LayoutReport, LeftPage, PageOut, PlacedWording, RepairOut, Rung  # Rung: also repair.Rung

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


@dataclass
class LayoutResult:
    overrides: LayoutOverrides  # what the final render was printed with (no measuring marks)
    pdf_path: Path  # the final render's PDF
    measure: LayoutMeasure  # the kept render's measure: the layout the final reproduces
    report: LayoutReport
    renders: int


@dataclass
class _Best:
    overrides: LayoutOverrides
    measure: LayoutMeasure
    holes: list[Hole]
    applied: list[Repair]  # the repairs that led to this render
    key: tuple[int, float]


def _existing_kinds(section_texts: dict[str, str]) -> list[str]:
    """The kinds of the chart marker lines in the bound Markdown, once each, in the order they print: the charts the document
    already carries (markers exist only for charts that rendered). They seed the pass's chart budget and the report's kinds_used."""
    kinds: list[str] = []
    for text in section_texts.values():
        for line in text.splitlines():
            match = MARKER_RE.match(line.strip())
            if match and match.group(1) not in kinds:
                kinds.append(match.group(1))
    return kinds


def run_layout_pass(render: Callable[[LayoutOverrides], tuple[Path, LayoutMeasure]], *, kit: "LayoutKit | None", kit_state: KitState,
                    draft_raw: dict, section_texts: dict[str, str], include_charts: bool, page_count_hint: int,
                    limits: Limits = LIMITS, seed: int) -> LayoutResult:
    """Render with measuring marks, find the holes, plan repairs and render again, until no holes remain, the plan changes
    nothing, or only the final render is left (a document renders at most limits.max_renders times: the measured renders and
    one without marks). The render with the fewest holes wins (then the least free space; the earlier of equals), and the final
    render reproduces it without the marks. render(overrides) prints the document with those overrides and answers the PDF and
    its measure. page_count_hint is the document's page count when a caller knows it, 0 for the first measured render's."""
    kinds = _existing_kinds(section_texts)
    state = PassState(used_kinds=set(kinds), added_per_section={}, tightened=0, fillers=0, charts_total=len(kinds))
    overrides, applied, planned, declined_all = LayoutOverrides(sentinels=True), [], [], []
    tried_glance, best, renders = 0, None, 0
    carried: dict[int, tuple[int, float]] = {}   # id(repair) -> the key of the first render that carried it
    fresh: list[Repair] = []                     # the repairs the last plan added: the next render is their first
    while True:
        _, measure = render(overrides)
        renders += 1
        holes = find_holes(measure, limits)
        key = (len(holes), sum(hole.free for hole in holes))  # fewest holes, then least free; the earlier render keeps a tie
        carried.update({id(r): key for r in fresh})
        if best is None or key < best.key:
            best = _Best(overrides, measure, holes, list(applied), key)
        if not holes or renders >= limits.max_renders - 1:  # one render is kept for the final
            break
        new, repairs, declined = plan_repairs(measure, kit, draft_raw=draft_raw, section_texts=section_texts, include_charts=include_charts,
                                              limits=limits, seed=seed, state=state, overrides=overrides)
        declined_all += declined
        if not repairs:  # the plan is idempotent: a fixed point
            break
        overrides, applied, planned, fresh = new, applied + repairs, planned + repairs, repairs
        tried_glance = max(tried_glance, new.glance_fit_level)
    final = replace(best.overrides, sentinels=False)  # the final reproduces the kept render without the measuring marks
    pdf_path, _ = render(final)
    renders += 1
    fills = {page.page: page.fill for page in best.measure.pages}
    report = LayoutReport(
        kit_state=kit_state, renders=renders,
        pages=[PageOut(page=page.page, fill=round(page.fill, 3), sections=list(page.sections)) for page in best.measure.pages],
        repairs=[RepairOut(page=r.hole.page, section=r.hole.section, rung=r.rung, detail=r.detail, kind=r.kind) for r in best.applied],
        declined=declined_all, kinds_used=kinds,
        left=[LeftPage(page=hole.page, fill=round(fills[hole.page], 3),
                       reason=_left_reason(hole, best.measure, best.overrides, kit=kit, tried_glance=tried_glance, planned=planned, applied=best.applied,
                                       carried=carried, kept_key=best.key))
              for hole in best.holes],
        wording=[PlacedWording(rung=r.rung, section=r.hole.section, text=r.wording) for r in best.applied if r.wording])
    return LayoutResult(overrides=final, pdf_path=pdf_path, measure=best.measure, report=report, renders=renders)


def _left_reason(hole: Hole, measure: LayoutMeasure, overrides: LayoutOverrides, *, kit: "LayoutKit | None", tried_glance: int,
                 planned: list[Repair], applied: list[Repair], carried: dict[int, tuple[int, float]] | None = None,
                 kept_key: tuple[int, float] | None = None) -> str:
    """Why a hole of the kept render stays. `planned` is every repair any render planned, kept or not; `applied` the ones the
    kept render carries; `carried` the key of the first render that carried each repair and `kept_key` the kept render's, which say
    why a repair was reverted. The glance says what its fit tried; any other page says why rung 1 could not close it, and, while no
    layout kit is ready, that the kit rungs were not available either."""
    if hole.section == GLANCE_HEADING:
        if hole.origin != "spill":
            return "glance page: Overview never packs onto the glance"
        tried = f"fit levels tried up to level {tried_glance}" if tried_glance else "no fit level was tried"
        return f"glance spills to a second page; {tried}"
    reason = _move_up_verdict(hole, measure, overrides, planned, applied, carried or {}, kept_key)
    return reason + ("; layout kit not ready" if kit is None else "")


def _why_reverted(theirs: tuple[int, float] | None, kept: tuple[int, float] | None) -> str:
    """How the render that carried a repair lost to the kept one, in the loop's own key order: holes, then free space, else a tie."""
    if theirs is None or kept is None:
        return ""
    if theirs[0] > kept[0]:
        return ": that render had more holes"
    return ": that render left more free space" if theirs[1] > kept[1] else ": that render was no better"


def _move_up_verdict(hole: Hole, measure: LayoutMeasure, overrides: LayoutOverrides, planned: list[Repair], applied: list[Repair],
                     carried: dict[int, tuple[int, float]], kept_key: tuple[int, float] | None) -> str:
    reverted = next((r for r in planned if (r.hole.page, r.hole.section) == (hole.page, hole.section) and r not in applied), None)
    if reverted is not None:  # a render that carried the repair lost to the one kept
        return f"{reverted.rung} ({reverted.detail}) was tried and reverted{_why_reverted(carried.get(id(reverted)), kept_key)}"
    own = next((end for end in measure.sections if end.heading == hole.section), None)
    if own is not None and own.page > hole.page:  # the hole is inside the section: nothing follows it that could move up
        return f"{hole.section} continues onto page {own.page}"
    follower = _follower(measure, hole)
    if follower.heading is None:
        return "no section follows"
    if follower.problem is not None:
        return f"{follower.heading} {follower.problem}"
    if not _fits(follower.height, hole):
        return f"{follower.heading} needs {follower.height:.2f} of a page, {hole.free:.2f} free"
    if follower.heading in (overrides.compact_headings or ()):
        return f"{follower.heading} was set to pack but still starts page {hole.page + 1}"
    return f"{follower.heading} ({follower.height:.2f} of a page) would move up; the render cap was reached"
