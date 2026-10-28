"""Holes and limits for the layout pass: which pages of a measured render are too empty to leave, and how empty.

The one place the pass's numbers live (spec §5.3). Imports the measurement dataclasses only, so any layout module can
read LIMITS without pulling in the renderer."""

from dataclasses import dataclass
from typing import Literal

from app.services.layout.measure import LayoutMeasure


@dataclass(frozen=True)
class Limits:
    not_hole_below: float = 0.25  # a page with less free space than this is full enough; the owner's rule
    small_max: float = 0.35  # free space from not_hole_below up to here is a small hole
    medium_max: float = 0.60  # up to here medium, from here large (the nearly empty page)
    max_renders: int = 4  # Chromium renders per PDF export
    max_charts: int = 5  # kit-added charts or tables per proposal; the glance and Pricing charts do not count
    max_charts_long: int = 8  # kit-added charts or tables per proposal; the glance and Pricing charts do not count
    long_doc_pages: int = 30
    max_added_per_section: int = 1  # a chart, table or pull line added to one section
    max_tightened: int = 2  # sections swapped for the kit's tighter text
    max_fillers: int = 1  # a new section for the largest hole nothing else closed
    max_labelled: int = 2  # proposed-approach figures placed alone in a hole (D3; §10 Q6)
    pull_line_max_words: int = 18


LIMITS = Limits()

HoleClass = Literal["small", "medium", "large"]


@dataclass(frozen=True)
class Hole:
    page: int
    section: str  # the section that owns the tail of the page
    free: float  # 1 - fill: the fraction of the page body left empty
    cls: HoleClass
    origin: Literal["section_last", "spill"]


def classify(free: float, limits: Limits = LIMITS) -> HoleClass | None:
    """None below not_hole_below; each class includes its lower bound (0.25 is small, 0.35 medium, 0.60 large)."""
    if free < limits.not_hole_below:
        return None
    if free < limits.small_max:
        return "small"
    if free < limits.medium_max:
        return "medium"
    return "large"


def find_holes(measure: LayoutMeasure, limits: Limits = LIMITS) -> list[Hole]:
    """The holes of one measured render, largest free fraction first and, among equals, in document order.

    A hole is a page with a body section on it and enough free space that is either a section's last page or a page a
    spill created (a section continuing from the page before). The first page of a section that runs on is not a hole:
    nothing can move there. The cover, the contents and the contract carry no section in the measure and are never holes."""
    holes: list[Hole] = []
    for index, page in enumerate(measure.pages):
        if not page.sections:
            continue
        free = 1 - page.fill
        cls = classify(free, limits)
        if cls is None:
            continue
        section = page.sections[-1]  # the section that owns the tail of the page
        previous = measure.pages[index - 1].sections if index else ()
        if section in previous:
            origin = "spill"  # a continuation page: the spill created it
        elif any(end.heading == section and end.page == page.page for end in measure.sections):
            origin = "section_last"
        else:
            continue
        holes.append(Hole(page.page, section, free, cls, origin))
    return sorted(holes, key=lambda hole: (-hole.free, hole.page))
