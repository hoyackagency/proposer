"""The layout pass (spec §5.3): the repair planner, and the loop that renders, measures and repairs until the document is as
full as it will get.

plan_repairs decides which holes of a measured render get which repair: one repair per hole per render, holes served largest
free fraction first (find_holes' order). It holds the first two rungs: the glance fit (the glance page itself, never packing)
and rung 1, move up (the next section packs onto the hole page when its measured height fits the free space); the kit rungs
(chart, labelled figure, tightened, filler, pull line) are added behind the same signature. run_layout_pass drives it over a render callable,
at most limits.max_renders renders, keeps the render with the fewest holes and writes the layout report. Neither renders
anything itself: the render callable does."""

import html
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import ValidationError

from app.services.charts import data, tables
from app.services.engagement import GLANCE_HEADING
from app.services.engine_pricing_render import MARKER_RE
from app.services.layout import registry
from app.services.layout.holes import LIMITS, Hole, Limits, find_holes
from app.services.layout.kit import (PROPOSED_LABEL, RISK_FIGURE_REASON, ChartCandidate, FillerSection, LayoutKit, _cells,  # noqa: F401
                                     _text_rule_hits, baseline_rule_hits, claim_rule_hits, proposed_label)
from app.services.layout.measure import PAGE_BODY_BOTTOM_IN, PAGE_BODY_TOP_IN, LayoutMeasure, PageFill
from app.services.layout.overrides import (FillerInsert, LayoutOverrides, SectionInsert, SectionReplace, split_prose_template)
from app.services.layout.overrides import prose_html as _prose_html
from app.services.layout.report import Declined, KitState, LayoutReport, LeftPage, PageOut, PlacedWording, RepairOut, Rung  # Rung: also repair.Rung

OVERVIEW_HEADING = "Overview & Objectives"
COMPACT_GAP_IN = 0.16  # the .section.compact top margin (design_tokens.py): a section packed under another starts this far below it
BODY_IN = PAGE_BODY_BOTTOM_IN - PAGE_BODY_TOP_IN  # 9.40: the body height a fill or a section height is a fraction of
GLANCE_FIT_STEPS = {1: "out-of-scope pointer", 2: "compact spacing", 3: "lower chart cap"}  # spec §5.3a, cumulative

# The reasons the report prints (spec §5.3, §5.6): per candidate, per hole, and why a hole stays.
CHARTS_OFF = "charts are off for this proposal"
BUDGET_SPENT = "the chart budget is spent"
SECTION_HAS_FIGURE = "a figure was already added to this section"
KIND_USED = "kind already used in this document"
NO_FIT = "no candidate fits the hole"
NO_CANDIDATE = "no chart candidate for this section"
GRAPH_TRIED = "graph tried: {reason}"
LABELLED_DETAIL = "{noun} figure (proposed approach)"
LABELLED_BUDGET = "two labelled figures are already placed"
SPANS_TIGHTENED = "adds; prose kept (section already tightened)"
PROPOSED_LABEL_PX = 24
RESIZE_DETAIL = "{kind} redrawn at {px} px for the measured hole (was {old} px)"
Redraw = Callable[[str, int], "ChartImage | None"]
LADDER = {"small": ("chart", "labelled_figure", "pull_line"),
          "medium": ("chart", "labelled_figure", "tighten"),
          "large": ("tighten_removes_page", "chart", "labelled_figure", "filler")}
SHORT_LADDER = {"small": ("chart", "pull_line"), "medium": ("chart",), "large": ("chart",)}
NOT_DRAWN = "the chart could not be drawn"
TEXT_RULE = "chart text fails the export text rules"
TIGHTEN_SHORT = "the tightened text does not pull the section back"
TIGHTEN_BUDGET = "two sections are already tightened"
NO_SPILL = "the section does not run onto this page"
ALREADY_REPLACED = "the section is already replaced"
FILLER_BUDGET = "a filler is already placed"
LEFT_SMALL = "no rung closed a small hole"
LEFT_MEDIUM = "no rung closed a medium hole"
LEFT_LARGE = "no rung closed a large hole"
LEFT = {"small": LEFT_SMALL, "medium": LEFT_MEDIUM, "large": LEFT_LARGE}
UNKNOWN_KIND = "unknown chart kind"
MOVES_UP = "the section moves up onto the previous page in this plan"
MOVE_UP_PREFIX = "move up: "
LEFT_FRONT = "front matter (contents, version history): reported, not repaired"
LEFT_CONTRACT = "contract (MSA / Statement of Work): reported, not repaired"
LEFT_SECTIONLESS = "no repairable section on this page"
LEFT_NOT_LAST = "not the section's last page: a keep rule moved the next block"
LAST_PAGE_SUFFIX = "; last page"
NEVER_PLANNED = "the render cap was reached before this page was planned (render {k} of {n})"
CHART_SMALL = "chart smaller than its hole (h {h:.2f}, free {free:.2f})"
REPAGINATED_NOTE = "the final render paginated differently; pages are from the measuring render"
PLACED_NOTE = "; a {what} was placed here and the page is still {fill:.2f} full"
PLANNED_ON = " (planned on render {k})"


@dataclass(frozen=True)
class Repair:
    hole: Hole
    rung: Rung
    detail: str
    wording: str | None  # the client-facing wording the repair places (None: it places none)
    kind: str | None  # the chart or table kind it places
    target: str | None = None  # the section it changes, if different from the hole's
    height: float | None = None  # the placed figure's fraction of a page body


class Stretched(NamedTuple):
    kind: str
    px: int
    title: str


@dataclass
class PassState:
    """Kinds are seeded from the document's charts; counters count kit-added figures only, including labelled and filler figures."""

    used_kinds: set[str]
    added_per_section: dict[str, int]
    tightened: int
    fillers: int
    charts_total: int
    labelled: int = 0
    used_filler_figures: set[str] = field(default_factory=set)
    stretched: dict[str, Stretched] = field(default_factory=dict)
    table_heights: dict[str, float] | None = None  # actual figure fractions; missing measurement means it cannot be placed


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


# -- the kit rungs (spec §5.3, §5.6, §5.7) ------------------------------------------------------------------------------


def _page(measure: LayoutMeasure, number: int) -> PageFill | None:
    return next((p for p in measure.pages if p.page == number), None)


def _extent(measure: LayoutMeasure, heading: str) -> tuple[int, float, float]:
    """(the page the section starts on, its measured height in inches, the height on its last page)."""
    ends = list(measure.sections)
    index = next(i for i, s in enumerate(ends) if s.heading == heading)
    end, prev = ends[index], ends[index - 1] if index else None
    if prev is not None and heading in (_page(measure, prev.page) or PageFill(prev.page, 0.0, ())).sections:   # packed: it starts where the previous section ends
        start_page, start_y = prev.page, prev.y_in
    else:
        first = min(p.page for p in measure.pages if heading in p.sections)   # a first-listed section starts on the first page that shows it
        start_page, start_y = (prev.page + 1 if prev is not None else first), PAGE_BODY_TOP_IN
    last = end.y_in - PAGE_BODY_TOP_IN
    if start_page == end.page:
        return start_page, end.y_in - start_y, last
    return start_page, (PAGE_BODY_BOTTOM_IN - start_y) + (end.page - start_page - 1) * (PAGE_BODY_BOTTOM_IN - PAGE_BODY_TOP_IN) + last, last


def section_extent(measure: LayoutMeasure, heading: str) -> tuple[float, float]:
    """(the section's measured height in inches, the height on its last page); pages are looked up by number, never by index."""
    _, total, last = _extent(measure, heading)
    return total, last


def initial_state(section_texts: dict[str, str]) -> PassState:
    """Seed used kinds from the document's marker lines; the kit-only figure budget starts at zero."""
    kinds = _existing_kinds(section_texts)
    used = set(kinds) | ({"hours"} if "phases" in kinds else set())  # Q1: no hours beside phases
    return PassState(used_kinds=used, added_per_section={}, tightened=0, fillers=0, charts_total=0)


def filler_candidates(kit: LayoutKit) -> list[ChartCandidate]:
    """One candidate per filler per kind the registry lists for its heading: rows = the filler's risks when it has any, else its rows.
    document_service hands these to resolve_kit beside the kit's own candidates, so a filler's heat map is drawn too."""
    out: list[ChartCandidate] = []
    for filler in kit.fillers:
        rows = [risk.model_dump() for risk in filler.risks] if filler.risks else list(filler.rows)
        out.extend(ChartCandidate(section=filler.heading, kind=k.key, rows=rows) for k in registry.kinds_for_section(filler.heading))
    return out


def _caption(candidate: ChartCandidate, kind: registry.ChartKind, image) -> str:
    """The figcaption _parse_markdown prints. A drawn chart: its caption, plus the assumption on a new line. A table: the action title
    registry code fills from its rows (spec §5.4, A4), never the kit's title; kinds without a schema fall back to the title."""
    if kind.renderer == "d3":
        caption = image.caption if image is not None else (candidate.title or kind.label)
        return f"{caption}\n{candidate.assumption}" if candidate.assumption else caption
    if kind.data_schema is not None:
        try:
            return registry.action_title(kind, kind.data_schema.model_validate({"rows": candidate.rows or []}))
        except (ValidationError, KeyError):
            pass
    return candidate.title or kind.label


def _wording(candidate: ChartCandidate, kind: registry.ChartKind, image) -> str:
    """What the owner reads in the report: the caption and, for a table, every row's cells (one row per line, cells joined by ' | ')."""
    if kind.renderer == "d3" and image is not None:
        return "\n".join(part for part in (image.title, _caption(candidate, kind, image)) if part)
    lines = [_caption(candidate, kind, image)]
    if kind.renderer == "table":
        lines += [" | ".join(_cells(row)) for row in candidate.rows or []]
    return "\n".join(lines)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _guard_figure_text(candidate: ChartCandidate, kind: registry.ChartKind, image, section: str,
                       section_text: str | None = None) -> list[str]:
    """The export text rules over everything the figure prints (spec §5.6, A6): a drawn chart's title, caption, alt and text nodes;
    a table's caption and string cells. The hit messages; empty when the figure may print."""
    if kind.renderer == "d3":
        texts = [image.title, image.caption, image.alt, *re.findall(r">([^<]+)</text>", image.svg)] if image is not None else []
    else:
        texts = [_caption(candidate, kind, None), *_strings(candidate.rows or [])]
    if section_text is not None and not registry.computes_own_data(kind):
        problems = claim_rule_hits(section, [*texts, *([candidate.title] if candidate.title else [])], section_text, candidate.source_quotes,
                                   candidate=candidate)
        if problems:
            return problems
    if kind.renderer == "table" and section_text is not None:
        return baseline_rule_hits(section, "\n".join(texts), section_text)
    return _text_rule_hits(section, "\n".join(texts))


def figure_html(candidate: ChartCandidate, kind: registry.ChartKind, images: dict | None) -> str | None:
    """The figure BODY of Task 5's insert contract (never a <figure>): the table for a table kind, the drawn SVG for a d3 kind;
    None when the image was not drawn."""
    if kind.renderer == "table":
        return tables.table_html(kind.key, candidate.rows or [], alt=_caption(candidate, kind, None))
    image = (images or {}).get(candidate.kind)
    return image.svg if image is not None else None


def table_figures(kit: LayoutKit) -> dict[str, str]:
    """All table options, rendered with the export's caption and conservative figure-number width."""
    result = {}
    for candidate in [*kit.candidates, *filler_candidates(kit)]:
        kind = registry.REGISTRY.get(candidate.kind)
        if kind is not None and kind.renderer == "table" and registry._validated(kind, candidate) is not None:
            result[registry.table_measure_key(candidate)] = tables.table_figure_html(
                kind.key, candidate.rows or [], title=_caption(candidate, kind, None), figure="99.99")
    return result


def _figure_height(kind: registry.ChartKind, candidate: ChartCandidate, image, table_heights: dict[str, float] | None,
                   *, px: int | None = None) -> float | None:
    if kind.renderer == "table" and table_heights is not None:
        return table_heights.get(registry.table_measure_key(candidate), math.inf)
    return registry.height_fraction(kind, candidate, title=image.title if image is not None else None, px=px)


def _image(kit: LayoutKit, kind: registry.ChartKind):
    return (kit.images or {}).get(kind.key) if kind.renderer == "d3" else None


def _drawn(candidate: ChartCandidate, kind: registry.ChartKind, every: list[ChartCandidate]) -> bool:
    """resolve_kit draws the first candidate of a kind (images are keyed by kind): any other same-kind candidate of a d3 kind that
    registry code does not compute has no drawing of its own (ruling P34)."""
    if kind.renderer != "d3" or registry.computes_own_data(kind):
        return True
    first = next((c for c in every if c.kind == candidate.kind), candidate)
    return first == candidate


def _chart_cap(page_count: int, limits: Limits) -> int:
    return limits.max_charts_long if page_count > limits.long_doc_pages else limits.max_charts


def _span_swap(spans: list[str], section_text: str) -> bool:
    """Whether every span still matches the section's text exactly, each removed once from a working copy before the next is tried
    (overlapping spans fail too): all or nothing, never half a swap (ruling P33)."""
    work = section_text
    for span in spans:
        at = work.find(span) if span.strip() else -1
        if at < 0:
            return False
        work = work[:at] + work[at + len(span):]
    return True


def _chart_rung(hole: Hole, kit: LayoutKit, *, cap: int, new: LayoutOverrides, state: PassState, section_texts: dict[str, str],
                include_charts: bool, limits: Limits, seed: int, declined: list[Declined], redraw: Redraw | None = None) -> Repair | None:
    where = f"page {hole.page} ({hole.section})"
    section = hole.section
    if not include_charts:
        declined.append(Declined(item=where, reason=CHARTS_OFF))
        return None
    if state.charts_total >= cap:
        declined.append(Declined(item=where, reason=BUDGET_SPENT))
        return None
    if state.added_per_section.get(section, 0) >= limits.max_added_per_section:
        declined.append(Declined(item=where, reason=SECTION_HAS_FIGURE))
        return None
    every = [*kit.candidates, *filler_candidates(kit)]
    pool: list[ChartCandidate] = []
    for candidate in kit.candidates:
        if candidate.section != section:
            continue
        item = f"candidate {candidate.kind} ({section})"
        kind = registry.REGISTRY.get(candidate.kind)
        if kind is None or kind.renderer is None:
            declined.append(Declined(item=item, reason=UNKNOWN_KIND))
        elif candidate.kind in state.used_kinds:
            declined.append(Declined(item=item, reason=KIND_USED))
        elif not _drawn(candidate, kind, every):
            declined.append(Declined(item=item, reason=NOT_DRAWN))
        else:
            footprint = registry.footprint_for(kind, candidate)
            if footprint not in registry.FOOTPRINTS_FOR_CLASS[hole.cls]:
                reason = f"{footprint} footprint does not serve a {hole.cls} hole" if footprint else "rows do not fit the kind's schema"
                declined.append(Declined(item=item, reason=reason))
            elif kind.renderer == "d3" and _image(kit, kind) is None:
                declined.append(Declined(item=item, reason=(kit.omitted or {}).get(candidate.kind, NOT_DRAWN)))
            else:
                pool.append(candidate)
    attempted_stretch: set[str] = set()
    while pool:
        pick = registry.choose(section, hole, pool, state.used_kinds, seed, table_heights=state.table_heights)
        if pick is None:
            break
        kind, item = registry.REGISTRY[pick.kind], f"candidate {pick.kind} ({section})"
        image = _image(kit, kind)
        target = None
        if kind.stretch_px is not None and redraw is not None:
            if kind.key in attempted_stretch:
                pool.remove(pick)
                continue
            attempted_stretch.add(kind.key)
            target = registry.stretch_target(kind, hole.free, image.title)
            image = redraw(kind.key, target)
            if image is None:
                declined.append(Declined(item=item, reason=NOT_DRAWN))
                pool.remove(pick)
                continue
        height = _figure_height(kind, pick, image, state.table_heights, px=target)
        if height is None:
            height = registry.FOOTPRINT_FRACTION[registry.footprint_for(kind, pick)]
        if height is not None and not hole.free - 0.25 <= height <= hole.free:
            declined.append(Declined(item=item, reason=NO_FIT))
            pool.remove(pick)
            continue
        if _guard_figure_text(pick, kind, image, section, section_texts.get(section, "")):
            declined.append(Declined(item=item, reason=TEXT_RULE))
            pool.remove(pick)
            continue
        body = figure_html(pick, kind, {**(kit.images or {}), kind.key: image} if target is not None else kit.images)
        if body is None:
            declined.append(Declined(item=item, reason=NOT_DRAWN))
            pool.remove(pick)
            continue
        new.inserts.append(SectionInsert(heading=section, html=body, wording=_caption(pick, kind, image), kind=pick.kind))
        if target is not None:
            state.stretched[section] = Stretched(kind.key, target, image.title)
        state.used_kinds.add(pick.kind)
        state.charts_total += 1
        state.added_per_section[section] = state.added_per_section.get(section, 0) + 1
        detail = "adds"
        if pick.replaces:
            if any(r.heading == section for r in new.replaces):
                detail = SPANS_TIGHTENED
            elif _span_swap(pick.replaces, section_texts.get(section, "")):
                new.remove_spans.setdefault(section, []).extend(pick.replaces)
                detail = f"replaces {len(pick.replaces)} span{'s' if len(pick.replaces) != 1 else ''}"
            else:
                detail = "adds; prose kept (replaced spans no longer match)"
        return Repair(hole, "chart", detail, _wording(pick, kind, image), pick.kind, height=height)
    reason = NO_FIT if any(c.section == section for c in kit.candidates) else NO_CANDIDATE
    declined.append(Declined(item=where, reason=reason))
    return None


def _resize_rung(hole: Hole, *, new: LayoutOverrides, state: PassState, redraw: Redraw | None,
                 declined: list[Declined]) -> Repair | None:
    """Grow an existing stretchable chart for the measured free space plus its own footprint."""
    if redraw is None or hole.section not in state.stretched:
        return None
    stretched = state.stretched[hole.section]
    kind = registry.REGISTRY[stretched.kind]
    old_height = registry.height_fraction(kind, None, title=stretched.title, px=stretched.px)
    target = registry.stretch_target(kind, hole.free + old_height, stretched.title)
    if target is None or target <= stretched.px:
        return None
    index = next((i for i, insert in enumerate(new.inserts)
                  if insert.heading == hole.section and insert.kind == stretched.kind), None)
    if index is None:
        return None
    drawn = redraw(stretched.kind, target)
    if drawn is None:
        declined.append(Declined(item=f"page {hole.page} ({hole.section})", reason=NOT_DRAWN))
        return None
    new.inserts[index] = replace(new.inserts[index], html=drawn.svg)
    state.stretched[hole.section] = Stretched(stretched.kind, target, drawn.title)
    return Repair(hole, "resize", RESIZE_DETAIL.format(kind=stretched.kind, px=target, old=stretched.px), None,
                  stretched.kind, height=registry.height_fraction(kind, None, title=drawn.title, px=target))


def _reported_detail(repair: Repair, overrides: LayoutOverrides) -> str:
    if repair.rung == "chart" and repair.detail.startswith("replaces") and any(
        replacement.heading == repair.hole.section for replacement in overrides.replaces
    ):
        return SPANS_TIGHTENED
    return repair.detail


def _tightened_rung(hole: Hole, kit: LayoutKit, *, measure: LayoutMeasure, new: LayoutOverrides, state: PassState, section_texts: dict[str, str],
                    limits: Limits, declined: list[Declined]) -> Repair | None:
    from app.services.document_service import _plain_text_for_layout

    section = hole.section
    where = f"page {hole.page} ({section})"
    tight = next((t for t in kit.tightened if t.section == section), None)
    if tight is None:
        return None
    if state.tightened >= limits.max_tightened:
        declined.append(Declined(item=where, reason=TIGHTEN_BUDGET))
        return None
    start_page, total, last = _extent(measure, section)
    # The prose alone is measured (ruling P72): the template blocks stay after a replacement and keep their height.
    original = len(_plain_text_for_layout(split_prose_template(section_texts.get(section, ""))[0]))
    ratio = len(_plain_text_for_layout(tight.text)) / original if original else 1.0
    if any(r.heading == section for r in new.replaces):
        declined.append(Declined(item=where, reason=ALREADY_REPLACED))
        return None
    if start_page >= hole.page:
        declined.append(Declined(item=where, reason=NO_SPILL))
        return None
    if total * (1 - ratio) < last:
        declined.append(Declined(item=where, reason=TIGHTEN_SHORT))
        return None
    new.replaces.append(SectionReplace(heading=section, html=_prose_html(tight.text), wording=tight.text))
    new.remove_spans.pop(section, None)
    state.tightened += 1
    return Repair(hole, "tightened", f"{ratio:.0%} of the original frees {total * (1 - ratio):.1f} in", tight.text, None)


def _filler_figures(kit: LayoutKit, kind_filter: Callable[[registry.ChartKind, float], bool], *, filler: FillerSection,
                    used_kinds: set[str], guard_section: str,
                    table_heights: dict[str, float] | None = None) -> list[tuple[ChartCandidate, registry.ChartKind, Any, float]]:
    """Valid, drawn filler figures, in stable registry priority order; guards stay absolute under the proposed label."""
    every = [*kit.candidates, *filler_candidates(kit)]
    fits: list[tuple[ChartCandidate, registry.ChartKind, Any, float]] = []
    for candidate in filler_candidates(kit.model_copy(update={"fillers": [filler]})):
        kind = registry.REGISTRY.get(candidate.kind)
        if kind is None or kind.renderer is None or candidate.kind in used_kinds or not _drawn(candidate, kind, every):
            continue
        image = _image(kit, kind)
        if kind.renderer == "d3" and image is None:
            continue
        if kind.data_schema is not None:
            validated = registry._validated(kind, candidate)
            if validated is None or (kind.min_density is not None and not kind.min_density(validated)):
                continue
        height = _figure_height(kind, candidate, image, table_heights)
        if height is None:
            footprint = registry.footprint_for(kind, candidate)
            if footprint is None:
                continue
            height = registry.FOOTPRINT_FRACTION[footprint]
        if kind_filter(kind, height) and not _guard_figure_text(candidate, kind, image, guard_section):
            fits.append((candidate, kind, image, height))
    return sorted(fits, key=lambda entry: entry[1].priority)


def _filler_rung(hole: Hole, kit: LayoutKit, *, cap: int, new: LayoutOverrides, state: PassState, include_charts: bool,
                 limits: Limits, seed: int, declined: list[Declined]) -> Repair | None:
    from app.services.document_service import PAGE_UNIT_CAPACITY, SECTION_HEADING_UNITS

    if not kit.fillers:  # nothing to place: the rung is skipped and the hole keeps its LEFT_* reason
        return None
    if state.fillers >= limits.max_fillers or new.filler is not None:
        declined.append(Declined(item=f"page {hole.page} ({hole.section})", reason=FILLER_BUDGET))
        return None
    filler = kit.fillers[seed % len(kit.fillers)]
    remaining = hole.free - (len(filler.text) + SECTION_HEADING_UNITS) / PAGE_UNIT_CAPACITY
    figure = None
    if include_charts and state.charts_total < cap and filler.key not in state.used_filler_figures:
        fits = _filler_figures(kit, lambda kind, h: h <= remaining, filler=filler, used_kinds=state.used_kinds,
                               guard_section=filler.heading, table_heights=state.table_heights)
        if fits:
            group = [entry for entry in fits if entry[1].priority == fits[0][1].priority]
            candidate, kind, image, height = group[seed % len(group)]
            body = figure_html(candidate, kind, kit.images)
            if body is not None:
                figure = (candidate, kind, image, body)
    markup = f'<p class="proposed-label">{html.escape(proposed_label(), quote=False)}</p>' + _prose_html(filler.text)
    wording = "\n".join([filler.heading, proposed_label(), filler.text])
    state.fillers += 1
    kind_key = None
    if figure is not None:
        candidate, kind, image, body = figure
        new.inserts.append(SectionInsert(heading=filler.heading, html=body, wording=_caption(candidate, kind, image), kind=kind.key))
        state.used_kinds.add(kind.key)
        state.charts_total += 1
        state.used_filler_figures.add(filler.key)
        kind_key = kind.key
        wording += "\n" + _wording(candidate, kind, image)
    new.filler = FillerInsert(after_heading=hole.section, heading=filler.heading, html=markup, wording=wording)
    return Repair(hole, "filler", f"{filler.key}; {'with' if figure else 'without'} figure", wording, kind_key, target=filler.heading)


def _labelled_rung(hole: Hole, kit: LayoutKit, *, cap: int, new: LayoutOverrides, state: PassState, include_charts: bool,
                   limits: Limits, seed: int, declined: list[Declined]) -> Repair | None:
    if not kit.fillers:
        return None
    section = hole.section
    where = f"page {hole.page} ({section})"
    reason = None
    if not include_charts:
        reason = CHARTS_OFF
    elif state.charts_total >= cap:
        reason = BUDGET_SPENT
    elif state.labelled >= limits.max_labelled:
        reason = LABELLED_BUDGET
    elif new.filler is not None:
        reason = FILLER_BUDGET
    elif state.added_per_section.get(section, 0) >= limits.max_added_per_section:
        reason = SECTION_HAS_FIGURE
    if reason is not None:
        declined.append(Declined(item=where, reason=reason))
        return None
    had_figures = False
    for index in range(len(kit.fillers)):
        filler = kit.fillers[(seed + index) % len(kit.fillers)]
        if filler.key in state.used_filler_figures:
            continue
        if filler.key == "risk_management" and len(filler.risks) < data.MIN_RISKS:
            declined.append(Declined(item=where, reason=RISK_FIGURE_REASON.format(n=len(filler.risks))))
            continue
        figures = _filler_figures(kit, lambda kind, h: True, filler=filler, used_kinds=state.used_kinds, guard_section=section,
                                  table_heights=state.table_heights)
        had_figures |= bool(figures)
        for candidate, kind, image, height in figures:
            placed_height = height + PROPOSED_LABEL_PX / registry.PAGE_BODY_PX
            if not hole.free - 0.25 <= placed_height <= hole.free:
                continue
            body = figure_html(candidate, kind, kit.images)
            if body is None:
                continue
            markup = f'<p class="proposed-label">{html.escape(proposed_label(), quote=False)}</p>' + body
            new.inserts.append(SectionInsert(heading=section, html=markup, wording=_caption(candidate, kind, image), kind=kind.key))
            state.labelled += 1
            state.charts_total += 1
            state.used_kinds.add(kind.key)
            state.used_filler_figures.add(filler.key)
            state.added_per_section[section] = state.added_per_section.get(section, 0) + 1
            noun = {"risk_management": "risk", "engagement_cadence": "cadence", "phase_gates": "phase-gate"}[filler.key]
            return Repair(hole, "labelled_figure", LABELLED_DETAIL.format(noun=noun),
                          proposed_label() + "\n" + _wording(candidate, kind, image), kind.key, height=placed_height)
    if had_figures:
        declined.append(Declined(item=where, reason=NO_FIT))
    return None


def _pull_line_rung(hole: Hole, kit: LayoutKit, *, new: LayoutOverrides, state: PassState, limits: Limits,
                    tried: list[str], section_text: str, declined: list[Declined]) -> Repair | None:
    section = hole.section
    line = next((p for p in kit.pull_lines if p.section == section), None)
    if line is None or state.added_per_section.get(section, 0) >= limits.max_added_per_section:
        return None
    problems = claim_rule_hits(section, [line.text], section_text)
    if problems:
        declined.append(Declined(item=f"pull line {section}", reason="; ".join(problems)))
        return None
    new.inserts.append(SectionInsert(heading=section, html=f'<div class="pull-line">{html.escape(line.text)}</div>', wording=line.text, kind=None))
    state.added_per_section[section] = state.added_per_section.get(section, 0) + 1
    return Repair(hole, "pull_line", GRAPH_TRIED.format(reason="; ".join(tried) or NO_CANDIDATE), line.text, None)


def _kit_rungs(hole: Hole, kit: LayoutKit, *, measure: LayoutMeasure, cap: int, new: LayoutOverrides, state: PassState,
               section_texts: dict[str, str], include_charts: bool, limits: Limits, seed: int,
               short_bid: bool, redraw: Redraw | None = None) -> tuple[Repair | None, list[Declined]]:
    """Walk D3's ladder, returning the first placement and all declines that led to it."""
    declined: list[Declined] = []

    def chart() -> Repair | None:
        return _chart_rung(hole, kit, cap=cap, new=new, state=state, section_texts=section_texts, include_charts=include_charts,
                           limits=limits, seed=seed, declined=declined, redraw=redraw)

    def labelled() -> Repair | None:
        return _labelled_rung(hole, kit, cap=cap, new=new, state=state, include_charts=include_charts,
                             limits=limits, seed=seed, declined=declined)

    def tighten() -> Repair | None:
        return _tightened_rung(hole, kit, measure=measure, new=new, state=state, section_texts=section_texts, limits=limits, declined=declined)

    def pull_line() -> Repair | None:
        tried = list(dict.fromkeys(d.reason for d in declined if d.item == f"page {hole.page} ({hole.section})"))
        return _pull_line_rung(hole, kit, new=new, state=state, limits=limits, tried=tried,
                               section_text=section_texts.get(hole.section, ""), declined=declined)

    def filler() -> Repair | None:
        return _filler_rung(hole, kit, cap=cap, new=new, state=state, include_charts=include_charts, limits=limits, seed=seed,
                            declined=declined)

    rungs = {"chart": chart, "labelled_figure": labelled, "tighten": tighten, "tighten_removes_page": tighten,
             "pull_line": pull_line, "filler": filler}
    for name in (SHORT_LADDER if short_bid else LADDER)[hole.cls]:
        repair = rungs[name]()
        if repair is not None:
            return repair, declined
    declined.append(Declined(item=f"page {hole.page} ({hole.section})", reason=LEFT[hole.cls]))
    return None, declined


def plan_repairs(measure: LayoutMeasure, kit: LayoutKit | None, *, draft_raw: dict, section_texts: dict[str, str],
                 include_charts: bool, limits: Limits, seed: int, state: PassState,
                 overrides: LayoutOverrides, short_bid: bool = False,
                 kept_page_count: int | None = None, redraw: Redraw | None = None) -> tuple[LayoutOverrides, list[Repair], list[Declined]]:
    """The next render's overrides, the repairs they carry (one per hole at most) and the candidates declined on the way. A
    copy of `overrides` is changed, never the one passed in; with nothing to repair the copy equals it and the list is empty,
    which is how the loop knows it has reached a fixed point."""
    new = replace(overrides, compact_headings=None if overrides.compact_headings is None else set(overrides.compact_headings),
                  inserts=list(overrides.inserts), replaces=list(overrides.replaces),
                  remove_spans={heading: list(spans) for heading, spans in overrides.remove_spans.items()})
    cap = _chart_cap(kept_page_count or measure.page_count, limits)
    holes = find_holes(measure, limits)
    served: dict[int, Repair] = {}   # hole index -> its repair, so the list keeps the holes' order
    moved: set[str] = set()          # the sections this plan moves up onto the previous page
    declined: list[Declined] = []
    # The glance fit and rung 1 run for every hole before any kit rung (F5): a section moved up in this plan leaves its own page, so a
    # kit figure sized to that page (it stood there alone) must not be added to it in the same plan, where it would overflow the
    # page the section moves onto. Rung 1 never moves a section that this plan gave a figure: no kit rung has run yet.
    for index, hole in enumerate(holes):
        if hole.section == GLANCE_HEADING:  # the glance fit, never packing (spec §5.3a)
            if hole.origin == "spill" and new.glance_fit_level < 3:
                new.glance_fit_level = _next_glance_level(new.glance_fit_level, section_texts)
                served[index] = Repair(hole, "glance_fit", f"level {new.glance_fit_level}: {GLANCE_FIT_STEPS[new.glance_fit_level]}", None, None)
            continue
        nxt, height = _next_section(measure, hole)  # rung 1: move up
        if nxt is not None and _fits(height, hole) and nxt not in (new.compact_headings or ()):
            # Read the plan's own set, not the input: two movers in one plan add up.
            new.compact_headings = effective_compact(measure) | (new.compact_headings or set()) | {nxt}
            moved.add(nxt)
            served[index] = Repair(hole, "move_up", f"{nxt} ({height:.2f} of a page) moves up under {hole.section}", None, None, target=nxt)
    if kit is not None:  # no kit: the plan ends after rung 1 and declines nothing
        for index, hole in enumerate(holes):
            if index in served or hole.section == GLANCE_HEADING:
                continue
            if hole.section in moved:
                declined.append(Declined(item=f"page {hole.page} ({hole.section})", reason=MOVES_UP))
                continue
            resized = _resize_rung(hole, new=new, state=state, redraw=redraw, declined=declined)
            if resized is not None:
                served[index] = resized
                continue
            repair, notes = _kit_rungs(hole, kit, measure=measure, cap=cap, new=new, state=state, section_texts=section_texts,
                                       include_charts=include_charts, limits=limits, seed=seed, short_bid=short_bid, redraw=redraw)
            declined += notes
            if repair is not None:
                served[index] = repair
    return new, [served[index] for index in sorted(served)], declined


@dataclass
class LayoutResult:
    overrides: LayoutOverrides  # what the final render was printed with (no measuring marks)
    pdf_path: Path  # the final render's PDF
    measure: LayoutMeasure  # the kept render's measure: the layout the final reproduces
    report: LayoutReport
    renders: int
    final_measure: LayoutMeasure  # the actual final PDF, measured without sentinels


@dataclass
class _Best:
    overrides: LayoutOverrides
    measure: LayoutMeasure
    holes: list[Hole]
    applied: list[Repair]  # the repairs that led to this render
    key: tuple[int, float]
    render: int


def _existing_kinds(section_texts: dict[str, str]) -> list[str]:
    """The kinds of the chart marker lines in the bound Markdown, once each, in the order they print: the charts the document
    already carries (markers exist only for charts that rendered). They seed used kinds and the report's kinds_used; kit-only counters start at zero."""
    kinds: list[str] = []
    for text in section_texts.values():
        for line in text.splitlines():
            match = MARKER_RE.match(line.strip())
            if match and match.group(1) not in kinds:
                kinds.append(match.group(1))
    return kinds


class _DeclineAttempt(NamedTuple):
    decline: Declined
    section: str | None
    end_offset: int | None


def _decline_attempt(decline: Declined, measure: LayoutMeasure) -> _DeclineAttempt:
    """Keep a planning page's position within its section, before later renders move it."""
    match = re.fullmatch(r"page (\d+) \((.+)\)", decline.item)
    if match is None:
        return _DeclineAttempt(decline, None, None)
    page, section = int(match.group(1)), match.group(2)
    end = next((end.page for end in measure.sections if end.heading == section), None)
    valid = any(p.page == page and section in p.sections for p in measure.pages)
    offset = end - page if valid and end is not None and end >= page else None
    return _DeclineAttempt(decline.model_copy(update={"planned_page": page}), section, offset)


def _reported_declines(attempts: Sequence[_DeclineAttempt], measure: LayoutMeasure) -> list[Declined]:
    """Remap history to the kept section page, never to unrelated body/front-matter/contract ink.

    A removed section or continuation page remains section-scoped history with its original
    planned_page/render provenance. Repeated and discarded attempts remain distinct.
    """
    ends = {end.heading: end.page for end in measure.sections}
    pages = {page.page: page.sections for page in measure.pages}
    result = []
    for decline, section, offset in attempts:
        if section is None:
            result.append(decline)
            continue
        page = ends[section] - offset if section in ends and offset is not None else None
        item = (f"page {page} ({section})" if section in pages.get(page, ())
                else f"section {section} (planning history)")
        result.append(decline.model_copy(update={"item": item}))
    return result


def run_layout_pass(render: Callable[[LayoutOverrides], tuple[Path, LayoutMeasure]], *, kit: LayoutKit | None, kit_state: KitState,
                    draft_raw: dict, section_texts: dict[str, str], include_charts: bool, page_count_hint: int,
                    limits: Limits = LIMITS, seed: int, short_bid: bool = False, redraw: Redraw | None = None,
                    table_heights: dict[str, float] | None = None) -> LayoutResult:
    """Render with measuring marks, find the holes, plan repairs and render again, until no holes remain, the plan changes
    nothing, or only the final render is left (a document renders at most limits.max_renders times: the measured renders and
    one without marks). The render with the fewest holes wins (then the least free space; the earlier of equals), and the final
    render reproduces it without the marks. render(overrides) prints the document with those overrides and answers the PDF and
    its measure. page_count_hint is the document's page count when a caller knows it, 0 for the first measured render's."""
    if kit_state != "ready":  # a stale, failed, running or absent kit is ignored entirely; the report still says which
        kit = None
    kinds = _existing_kinds(section_texts)
    state = initial_state(section_texts)
    state.table_heights = table_heights
    overrides, applied, planned = LayoutOverrides(sentinels=True), [], []
    declined_all: list[_DeclineAttempt] = []
    left_by_section: dict[str, Declined] = {}
    # Preserve each page's latest planning result, even when a fallback succeeds
    # and there is no LEFT decline. Offsets from the section end survive earlier
    # page shifts without merging separate continuation pages of the same section.
    budget_plans: dict[int, dict[tuple[str, int], str | None]] = {}
    planned_renders: set[int] = set()
    planned_on: dict[int, int] = {}
    tried_glance, best, renders = 0, None, 0
    carried: dict[int, tuple[int, float]] = {}   # id(repair) -> the key of the first render that carried it
    fresh: list[Repair] = []                     # the repairs the last plan added: the next render is their first
    while True:
        _, measure = render(overrides)
        renders += 1
        holes = find_holes(measure, limits)
        # Repair eligibility excludes the first page of a continuing section: no
        # later section can move into that space. Quality must still count it.
        # Otherwise an oversized figure can push onto a new page, hide its old
        # page's hole from find_holes(), and make a worse render appear better.
        body_free = [1 - page.fill for page in measure.pages
                     if page.sections and 1 - page.fill >= limits.not_hole_below]
        key = (len(body_free), sum(body_free))  # fewest body holes, then least free; earlier keeps a tie
        carried.update({id(r): key for r in fresh})
        if best is None or key < best.key:
            best = _Best(overrides, measure, holes, list(applied), key, renders)
        if not holes or renders >= limits.max_renders - 1:  # one render is kept for the final
            break
        new, repairs, declined = plan_repairs(measure, kit, draft_raw=draft_raw, section_texts=section_texts, include_charts=include_charts,
                                              limits=limits, seed=seed, state=state, overrides=overrides, short_bid=short_bid,
                                              kept_page_count=best.measure.page_count, redraw=redraw)
        planned_renders.add(renders)
        planned_on.update({id(r): renders for r in repairs})
        section_ends = {end.heading: end.page for end in measure.sections}
        budget_plans[renders] = {
            (hole.section, section_ends[hole.section] - hole.page): next(
                (d.reason for d in declined if d.item == f"page {hole.page} ({hole.section})" and d.reason == BUDGET_SPENT), None)
            for hole in holes if hole.section in section_ends}
        last_other: dict[str, str] = {}
        for decline in declined:
            decline = decline.model_copy(update={"render": renders})
            declined_all.append(_decline_attempt(decline, measure))
            match = re.fullmatch(r"page \d+ \((.+)\)", decline.item)
            if match is None:
                continue
            section = match.group(1)
            if decline.reason in LEFT.values():
                reason = decline.reason
                if section in last_other:
                    reason += ": " + last_other[section]
                left_by_section[section] = decline.model_copy(update={"reason": reason})
            elif decline.reason != NO_FIT:
                last_other[section] = decline.reason
        if not repairs:  # the plan is idempotent: a fixed point
            break
        overrides, applied, planned, fresh = new, applied + repairs, planned + repairs, repairs
        tried_glance = max(tried_glance, new.glance_fit_level)
    final = replace(best.overrides, sentinels=False)  # the final reproduces the kept render without the measuring marks
    pdf_path, final_measure = render(final)
    renders += 1
    fills = {page.page: page.fill for page in best.measure.pages}
    ends = {end.heading: end for end in best.measure.sections}
    repair_rows: list[RepairOut] = []
    placed: list[tuple[Repair, int]] = []
    for repair in best.applied:
        section = repair.target or repair.hole.section
        detail = _reported_detail(repair, best.overrides)
        if section not in ends:
            page = repair.hole.page
            detail += PLANNED_ON.format(k=planned_on[id(repair)])
        elif repair.rung == "move_up":
            page = _extent(best.measure, section)[0]
        else:
            page = ends[section].page
        placed.append((repair, page))
        row = RepairOut(page=page, section=section, rung=repair.rung, detail=detail, kind=repair.kind,
                        planned_page=repair.hole.page, render=planned_on[id(repair)])
        if row.rung == "glance_fit" and repair_rows and repair_rows[-1].rung == "glance_fit":
            repair_rows[-1] = row
        else:
            repair_rows.append(row)
    unplanned = (best.render, limits.max_renders) if planned_renders and best.render not in planned_renders else None
    kept_charts = sum(r.kind is not None and r.rung in ("chart", "labelled_figure", "filler") for r in best.applied)
    kept_budget_plans = ([plan for render_number, plan in budget_plans.items() if render_number <= best.render]
                         if kept_charts >= _chart_cap(best.measure.page_count, limits) else [])
    left = [LeftPage(page=hole.page, fill=round(fills[hole.page], 3),
                     reason=_left_reason(hole, best.measure, best.overrides, kit=kit, tried_glance=tried_glance, planned=planned,
                                         applied=best.applied, carried=carried, kept_key=best.key, left_by_section=left_by_section,
                                         unplanned=unplanned, placed=placed, planned_on=planned_on, fill=fills[hole.page],
                                         budget_plans=kept_budget_plans))
            for hole in best.holes]
    hole_pages = {hole.page for hole in best.holes}
    sectioned = [page.page for page in best.measure.pages if page.sections]
    last_page = max((page.page for page in best.measure.pages), default=0)
    for page in sorted(best.measure.pages, key=lambda page: page.page):
        if page.page in hole_pages or 1 - page.fill < limits.not_hole_below:
            continue
        scope = "body"
        if not page.sections:
            if page.page <= 1:
                continue
            if sectioned and page.page < min(sectioned):
                scope, reason = "front_matter", LEFT_FRONT
            elif sectioned and page.page > max(sectioned):
                scope, reason = "contract", LEFT_CONTRACT
            else:
                reason = LEFT_SECTIONLESS
        elif page.sections[-1] in ends and ends[page.sections[-1]].page != page.page:
            reason = LEFT_NOT_LAST
        else:
            continue
        if page.page == last_page:
            reason += LAST_PAGE_SUFFIX
        left.append(LeftPage(page=page.page, fill=round(page.fill, 3), reason=reason, scope=scope))
    repaginated = final_measure.page_count != best.measure.page_count
    report = LayoutReport(
        kit_state=kit_state, renders=renders,
        pages=[PageOut(page=page.page, fill=round(page.fill, 3), sections=list(page.sections)) for page in best.measure.pages],
        repairs=repair_rows, declined=_reported_declines(declined_all, best.measure),
        kinds_used=[*kinds, *dict.fromkeys(r.kind for r in best.applied if r.kind and r.kind not in kinds)],
        left=left,
        wording=[PlacedWording(rung=r.rung, section=r.target or r.hole.section, text=r.wording) for r in best.applied if r.wording],
        repaginated=repaginated, note=REPAGINATED_NOTE if repaginated else None)
    return LayoutResult(overrides=final, pdf_path=pdf_path, measure=best.measure, report=report, renders=renders,
                        final_measure=final_measure)


def _left_reason(hole: Hole, measure: LayoutMeasure, overrides: LayoutOverrides, *, kit: LayoutKit | None, tried_glance: int,
                 planned: list[Repair], applied: list[Repair], declined: list[Declined] | None = None,
                 carried: dict[int, tuple[int, float]] | None = None, kept_key: tuple[int, float] | None = None,
                 left_by_section: dict[str, Declined] | None = None, unplanned: tuple[int, int] | None = None,
                 placed: Sequence[tuple[Repair, int]] = (), planned_on: dict[int, int] | None = None, fill: float = 0.0,
                 budget_plans: Sequence[dict[tuple[str, int], str | None]] = ()) -> str:
    """Explain the kept hole using its latest figure state, planning history and section's declines."""
    if hole.section == GLANCE_HEADING:
        if hole.origin != "spill":
            return "glance page: Overview never packs onto the glance"
        tried = f"fit levels tried up to level {tried_glance}" if tried_glance else "no fit level was tried"
        return f"glance spills to a second page; {tried}"
    # A later resize is authoritative over the original chart height (F6). Labelled figures share this reporting path.
    figure = next((r for r, page in reversed(placed) if page == hole.page and r.rung in ("chart", "resize", "labelled_figure")
                   and r.height is not None), None)
    if figure is not None:
        reason = CHART_SMALL.format(h=figure.height, free=hole.free)
        section = figure.target or figure.hole.section
        end = next((end for end in measure.sections if end.heading == section), None)
        if end is not None:
            key = (section, end.page - hole.page)
            budget = next((plan[key] for plan in reversed(budget_plans) if key in plan), None)
            if budget is not None:
                reason += "; " + budget
        return reason
    reason = _move_up_verdict(hole, measure, overrides, planned, applied, declined or [], carried or {}, kept_key,
                              left_by_section=left_by_section, planned_on=planned_on)
    if unplanned is not None:
        notes = ""
        for repair, page in placed:
            if page != hole.page or repair.rung in ("move_up", "glance_fit"):
                continue
            what = {"filler": f"filler ({repair.detail.split(';')[0]})", "chart": f"chart ({repair.kind})",
                    "resize": f"chart ({repair.kind})", "labelled_figure": f"labelled figure ({repair.kind})",
                    "pull_line": "pull line", "tightened": "tightened text"}[repair.rung]
            notes += PLACED_NOTE.format(what=what, fill=fill)
        reason = NEVER_PLANNED.format(k=unplanned[0], n=unplanned[1]) + notes + "; " + reason
    return reason + ("; layout kit not ready" if kit is None else "")


def _why_reverted(theirs: tuple[int, float] | None, kept: tuple[int, float] | None) -> str:
    """How the render that carried a repair lost to the kept one, in the loop's own key order: holes, then free space, else a tie."""
    if theirs is None or kept is None:
        return ""
    if theirs[0] > kept[0]:
        return ": that render had more holes"
    return ": that render left more free space" if theirs[1] > kept[1] else ": that render was no better"


def _move_up_verdict(hole: Hole, measure: LayoutMeasure, overrides: LayoutOverrides, planned: list[Repair], applied: list[Repair],
                     declined: list[Declined], carried: dict[int, tuple[int, float]], kept_key: tuple[int, float] | None, *,
                     left_by_section: dict[str, Declined] | None = None, planned_on: dict[int, int] | None = None) -> str:
    reverted = next((r for r in planned if (r.hole.page, r.hole.section) == (hole.page, hole.section) and r not in applied), None)
    if reverted is not None:  # a render that carried the repair lost to the one kept
        return f"{reverted.rung} ({reverted.detail}) was tried and reverted{_why_reverted(carried.get(id(reverted)), kept_key)}"
    own = next((end for end in measure.sections if end.heading == hole.section), None)
    inside = own is not None and own.page > hole.page  # the hole is inside the section: nothing follows it that could move up
    follower = _follower(measure, hole)
    if not inside and follower.heading is not None and follower.problem is None and _fits(follower.height, hole):
        if follower.heading not in (overrides.compact_headings or ()):  # rung 1 would have fired: only the render cap stopped it
            return MOVE_UP_PREFIX + f"{follower.heading} ({follower.height:.2f} of a page) would move up; the render cap was reached"
    where = f"page {hole.page} ({hole.section})"
    carried_here = any((r.hole.page, r.hole.section) == (hole.page, hole.section) for r in applied)
    if left_by_section is None:
        left = next((d.reason for d in reversed(declined) if d.item == where and d.reason in LEFT.values()), None)
    else:
        decline = left_by_section.get(hole.section)
        carried_here = decline is not None and any(
            (r.target or r.hole.section) == hole.section and (planned_on or {}).get(id(r), 0) >= (decline.render or 0)
            for r in applied)
        left = decline.reason if decline is not None else None
    if left is not None and not carried_here:  # the kit rungs ran for this hole and none closed it
        return left
    if inside:
        return f"{hole.section} continues onto page {own.page}"
    if follower.heading is None:
        return MOVE_UP_PREFIX + "no section follows"
    if follower.problem is not None:
        return MOVE_UP_PREFIX + f"the next section {follower.heading} {follower.problem}"
    if not _fits(follower.height, hole):
        return MOVE_UP_PREFIX + f"the next section {follower.heading} needs {follower.height:.2f} of a page, {hole.free:.2f} free"
    return MOVE_UP_PREFIX + f"the next section {follower.heading} was set to pack but still starts page {hole.page + 1}"
