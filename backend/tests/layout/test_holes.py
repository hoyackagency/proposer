"""Hole classification and ordering over a measured layout (pure; nothing rendered)."""

import pytest

from app.services.layout.holes import LIMITS, Hole, Limits, classify, find_holes
from app.services.layout.measure import LayoutMeasure, PageFill, SectionEnd

GLANCE, OVERVIEW, ISSUES, SOLUTIONS, SCOPE, PRICING = (
    "Engagement at a Glance", "Overview & Objectives", "Issues You Face", "Solutions That Define Success",
    "Scope Limitations (Phase 1)", "Pricing")


def _measure(pages: list[tuple[float, tuple[str, ...]]], ends: dict[str, tuple[int, float]], first_page: int = 1) -> LayoutMeasure:
    """pages: (fill, sections on the page) from first_page on; ends: heading -> (page, y_in) of the section's lowest ink."""
    fills = tuple(PageFill(page=first_page + i, fill=fill, sections=sections) for i, (fill, sections) in enumerate(pages))
    return LayoutMeasure(page_count=first_page + len(pages) - 1, pages=fills,
                         sections=tuple(SectionEnd(heading=h, page=pg, y_in=y) for h, (pg, y) in ends.items()))


@pytest.mark.parametrize("free, expected", [
    (0.0, None), (0.2499, None), (0.25, "small"), (0.3499, "small"), (0.35, "medium"), (0.5999, "medium"), (0.60, "large"), (1.0, "large")])
def test_classify_thresholds(free, expected) -> None:
    assert classify(free) == expected
    # The one constants block (Global Constraints): these exact values.
    assert LIMITS == Limits() == Limits(not_hole_below=0.25, small_max=0.35, medium_max=0.60, max_renders=4, max_charts=5,
                                        max_charts_long=8, long_doc_pages=30, max_added_per_section=1, max_tightened=2,
                                        max_fillers=1, max_labelled=2, pull_line_max_words=18)
    assert classify(0.26, Limits(not_hole_below=0.30)) is None


def test_find_holes_orders_largest_first_ties_document_order() -> None:
    measure = _measure([
        (0.30, ()),                 # page 1: the cover; no body section, never a hole
        (0.20, ()),                 # page 2: TOC and version history
        (0.90, (GLANCE,)),          # page 3
        (0.40, (OVERVIEW,)),        # page 4: Overview ends here -> 0.60 free, large, section_last
        (0.80, (ISSUES,)),          # page 5: 0.20 free -> not a hole
        (0.50, (SOLUTIONS,)),       # page 6: Solutions starts here and runs on (a figure jumped) -> not a hole
        (0.40, (SOLUTIONS,)),       # page 7: the page the spill created -> 0.60 free, large, spill
        (0.70, (SCOPE, PRICING)),   # page 8: Pricing packed under Scope and ending here -> 0.30 free, small, section_last
    ], ends={GLANCE: (3, 9.2), OVERVIEW: (4, 4.5), ISSUES: (5, 8.3), SOLUTIONS: (7, 4.5), SCOPE: (8, 3.0), PRICING: (8, 7.3)})
    holes = find_holes(measure)
    assert [(h.page, h.section, h.cls, h.origin) for h in holes] == [
        (4, OVERVIEW, "large", "section_last"), (7, SOLUTIONS, "large", "spill"), (8, PRICING, "small", "section_last")]
    assert [round(h.free, 2) for h in holes] == [0.60, 0.60, 0.30] and all(isinstance(h, Hole) for h in holes)
    assert find_holes(measure, Limits(not_hole_below=0.61)) == []
