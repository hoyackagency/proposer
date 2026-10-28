"""Task 6: the repair planner's first rung (move up) and the glance fit, over hand-built measures (nothing rendered)."""

from app.services.layout.holes import LIMITS
from app.services.layout.measure import PAGE_BODY_BOTTOM_IN, PAGE_BODY_TOP_IN
from app.services.layout.overrides import LayoutOverrides
from app.services.layout.repair import PassState, Repair, plan_repairs
from tests.layout.test_holes import GLANCE, ISSUES, OVERVIEW, PRICING, SCOPE, SOLUTIONS, _measure

EXEC = "Executive Summary"
BODY_IN = PAGE_BODY_BOTTOM_IN - PAGE_BODY_TOP_IN  # 9.40


def _y(fraction: float) -> float:
    """Inches from the page top where a section ends when its body fills `fraction` of the page."""
    return round(PAGE_BODY_TOP_IN + fraction * BODY_IN, 3)


def _plan(measure, overrides=None, section_texts=None):
    state = PassState(used_kinds=set(), added_per_section={}, tightened=0, fillers=0, charts_total=0)
    return plan_repairs(measure, None, draft_raw={}, section_texts=section_texts or {}, include_charts=True, limits=LIMITS, seed=7,
                        state=state, overrides=overrides or LayoutOverrides(sentinels=True))


def test_move_up_packs_next_section_when_measured_height_fits() -> None:
    # Issues ends at 0.55 of page 5 (0.45 free); Solutions fills 0.30 of page 6 and ends there: it fits with the compact gap.
    # Solutions' own page (0.70 free, served first) cannot take Pricing (0.95 of a page).
    pages = [(0.95, (GLANCE,)), (0.90, (OVERVIEW,)), (0.55, (ISSUES,)), (0.30, (SOLUTIONS,)), (0.95, (PRICING,))]
    ends = {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.90)), ISSUES: (5, _y(0.55)), SOLUTIONS: (6, _y(0.30)), PRICING: (7, _y(0.95))}
    overrides, repairs, declined = _plan(_measure(pages, ends, first_page=3))
    assert overrides.compact_headings == {SOLUTIONS} and overrides.sentinels is True and declined == []
    assert [(r.hole.page, r.hole.section, r.rung, r.kind, r.wording) for r in repairs] == [(5, ISSUES, "move_up", None, None)]
    assert SOLUTIONS in repairs[0].detail and "moves up under Issues You Face" in repairs[0].detail and "page 5" not in repairs[0].detail and isinstance(repairs[0], Repair)
    # Solutions at 0.50 of its page: 0.50 plus the gap is more than 0.45 free -> nothing moves, the overrides come back unchanged.
    tall = _measure([*pages[:3], (0.50, (SOLUTIONS,)), pages[4]], {**ends, SOLUTIONS: (6, _y(0.50))}, first_page=3)
    assert _plan(tall)[0] == LayoutOverrides(sentinels=True) and _plan(tall)[1] == []
    # The renderer's own packing is kept: Pricing already shares Scope's page, so the override set carries it too.
    packed = _measure([(0.95, (GLANCE,)), (0.90, (OVERVIEW,)), (0.95, (ISSUES,)), (0.95, (SOLUTIONS,)), (0.55, (SCOPE, PRICING)), (0.25, (EXEC,))],
                      {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.9)), ISSUES: (5, _y(0.95)), SOLUTIONS: (6, _y(0.95)),
                       SCOPE: (7, _y(0.2)), PRICING: (7, _y(0.55)), EXEC: (8, _y(0.25))}, first_page=3)
    overrides, repairs, _ = _plan(packed)
    assert overrides.compact_headings == {PRICING, EXEC} and [r.hole.page for r in repairs] == [7]
    # A section already in the override set is never proposed twice (the loop stops when the plan is idempotent).
    assert _plan(packed, overrides)[1] == []
    # Two movers in one plan add up (one repair per hole per render, P20): Overview's page has 0.50 free with Issues next at
    # 0.30 tall, Scope's page 0.50 free with Pricing next at 0.30 tall. The second move must not overwrite the first.
    two = _measure([(0.95, (GLANCE,)), (0.50, (OVERVIEW,)), (0.30, (ISSUES,)), (0.95, (SOLUTIONS,)), (0.50, (SCOPE,)), (0.30, (PRICING,))],
                   {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.50)), ISSUES: (5, _y(0.30)), SOLUTIONS: (6, _y(0.95)),
                    SCOPE: (7, _y(0.50)), PRICING: (8, _y(0.30))}, first_page=3)
    overrides, repairs, _ = _plan(two)
    assert overrides.compact_headings == {ISSUES, PRICING}
    assert [(r.hole.page, r.hole.section, r.rung) for r in repairs] == [(4, OVERVIEW, "move_up"), (7, SCOPE, "move_up")]
    assert ISSUES in repairs[0].detail and PRICING in repairs[1].detail
    assert _plan(two, overrides)[1] == [] and _plan(two, overrides)[0] == overrides  # the fixed point: nothing left to propose


def test_move_up_never_packs_overview_onto_glance() -> None:
    # The glance ends at 0.50 of page 3 and Overview (0.30 of page 4) would fit: it still never moves (spec §5.3a).
    fits = _measure([(0.50, (GLANCE,)), (0.30, (OVERVIEW,)), (0.95, (ISSUES,))],
                    {GLANCE: (3, _y(0.5)), OVERVIEW: (4, _y(0.3)), ISSUES: (5, _y(0.95))}, first_page=3)
    overrides, repairs, _ = _plan(fits)
    assert overrides.compact_headings is None and repairs == []
    # A glance on two pages takes the glance fit, one level per render, never a move: levels 1, 2, 3 and then nothing.
    spilled = _measure([(0.98, (GLANCE,)), (0.10, (GLANCE,)), (0.90, (OVERVIEW,))],
                       {GLANCE: (4, _y(0.10)), OVERVIEW: (5, _y(0.9))}, first_page=3)
    overrides, repairs, _ = _plan(spilled)
    assert overrides.glance_fit_level == 1 and overrides.compact_headings is None
    assert [(r.hole.page, r.rung, r.detail) for r in repairs] == [(4, "glance_fit", "level 1: out-of-scope pointer")]
    assert _plan(spilled, LayoutOverrides(sentinels=True, glance_fit_level=1))[1][0].detail == "level 2: compact spacing"
    assert _plan(spilled, LayoutOverrides(sentinels=True, glance_fit_level=2))[1][0].detail == "level 3: lower chart cap"
    assert _plan(spilled, LayoutOverrides(sentinels=True, glance_fit_level=3))[1] == []


def _glance_text(*bullets: str, pointer: bool = False) -> dict[str, str]:
    """The bound glance section as section_texts holds it: a table, the assumptions, and an Out of scope block."""
    out = ["**Out of scope**", "", *[f"- {bullet}" for bullet in bullets]] if bullets or pointer else []
    if pointer:
        out += ["", "See Scope Limitations (Phase 1)."]
    return {GLANCE: "\n".join(["Summary.", "", "**Assumptions**", "", "- Kickoff is confirmed.", *([""] + out if out else [])])}


def test_glance_fit_skips_level_one_when_it_cannot_gain() -> None:
    """P69: with at most one Out of scope bullet the pointer line is as tall as that bullet, so level 1 gains nothing and a
    render spent on it can leave the glance unfitted inside the four-render cap. Level 2 includes level 1's effect, so the
    first step is level 2; with two or more bullets, or with no glance text to count, level 1 stays the first step."""
    spilled = _measure([(0.98, (GLANCE,)), (0.10, (GLANCE,)), (0.90, (OVERVIEW,))],
                       {GLANCE: (4, _y(0.10)), OVERVIEW: (5, _y(0.9))}, first_page=3)
    for texts in (_glance_text("Hosting is excluded."), _glance_text(), _glance_text("Hosting is excluded.", pointer=True)):
        overrides, repairs, _ = _plan(spilled, section_texts=texts)
        assert overrides.glance_fit_level == 2, texts
        assert [(r.hole.page, r.rung, r.detail) for r in repairs] == [(4, "glance_fit", "level 2: compact spacing")], texts
        assert _plan(spilled, overrides, section_texts=texts)[1][0].detail == "level 3: lower chart cap"
        assert _plan(spilled, LayoutOverrides(sentinels=True, glance_fit_level=3), section_texts=texts)[1] == []
    for texts in (_glance_text("Hosting is excluded.", "Training is excluded."), {}, {OVERVIEW: "No glance text here."}):
        overrides, repairs, _ = _plan(spilled, section_texts=texts)
        assert overrides.glance_fit_level == 1 and [r.detail for r in repairs] == ["level 1: out-of-scope pointer"], texts
        assert _plan(spilled, overrides, section_texts=texts)[1][0].detail == "level 2: compact spacing"
    # The bullets counted are the ones under the Out of scope label only (the assumptions above it are not exclusions).
    many_assumptions = {GLANCE: "**Assumptions**\n\n- One.\n- Two.\n- Three.\n\n**Out of scope**\n\n- Only exclusion."}
    assert _plan(spilled, section_texts=many_assumptions)[0].glance_fit_level == 2
