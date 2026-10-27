"""Task 6: the render–measure–repair loop over a scripted render callable, and the export's layout report."""

from dataclasses import replace
from pathlib import Path

from app.services.layout.holes import LIMITS, find_holes
from app.services.layout.overrides import LayoutOverrides
from app.services.layout.repair import _existing_kinds, _left_reason, run_layout_pass
from app.services.layout.report import PageOut
from tests.layout.test_holes import GLANCE, ISSUES, OVERVIEW, PRICING, SCOPE, SOLUTIONS, _measure
from tests.layout.test_repair_rung1 import EXEC, _y


def _scripted(measures):
    """A render callable answering call k with measures[k] (the last repeats); records every overrides it was given."""
    calls: list[LayoutOverrides] = []

    def render(overrides):
        calls.append(overrides)
        return Path(f"/render-{len(calls)}.pdf"), measures[min(len(calls) - 1, len(measures) - 1)]

    return render, calls


def _run(render, section_texts=None, **kw):
    return run_layout_pass(render, kit=None, kit_state="absent", draft_raw={}, section_texts=section_texts or {}, include_charts=True,
                           page_count_hint=0, seed=7, **kw)


def test_layout_loop_keeps_best_render() -> None:
    # Render 1: three holes by find_holes — page 5 (Issues ends at 0.30: 0.70 free), page 7 (Solutions' spill, 0.60) and page 4
    # (Overview, 0.45); served largest first. Issues' own page is a hole too (a section that ends short is one), and only the
    # Overview hole has a mover: Issues (0.30 of page 5) fits under it. Solutions runs more than a page, Pricing is 0.90 tall.
    first = _measure([(0.95, (GLANCE,)), (0.55, (OVERVIEW,)), (0.30, (ISSUES,)), (0.98, (SOLUTIONS,)), (0.40, (SOLUTIONS,)), (0.90, (PRICING,))],
                     {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.55)), ISSUES: (5, _y(0.30)), SOLUTIONS: (7, _y(0.40)), PRICING: (8, _y(0.9))}, first_page=3)
    # Render 2 (Issues packed): the move opened holes instead — four, served largest free first: p6 (Solutions' spill, 0.60 free,
    # large), p9 (Executive Summary ends at 0.50: 0.50 free), p8 (Pricing ends at 0.55: 0.45), p7 (Scope ends at 0.60: 0.40), so its
    # key is (4, 1.95) against render 1's (3, 0.70 + 0.60 + 0.45 = 1.75). Nothing left fits anywhere (rung 1: height + 0.16 / 9.40 =
    # height + 0.017 <= free): Scope 0.617 > 0.60 under p6, Executive Summary 0.517 > 0.45 under p8, Pricing 0.567 > 0.40 under p7,
    # and nothing follows p9 — the plan is empty, the loop stops after two measured renders and the final reproduces render 1.
    second = _measure([(0.95, (GLANCE,)), (0.87, (OVERVIEW, ISSUES)), (0.98, (SOLUTIONS,)), (0.40, (SOLUTIONS,)), (0.60, (SCOPE,)), (0.55, (PRICING,)), (0.50, (EXEC,))],
                      {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.5)), ISSUES: (4, _y(0.87)), SOLUTIONS: (6, _y(0.40)), SCOPE: (7, _y(0.6)), PRICING: (8, _y(0.55)), EXEC: (9, _y(0.50))}, first_page=3)
    render, calls = _scripted([first, second])
    result = _run(render)
    assert [c.sentinels for c in calls] == [True, True, False] and calls[1].compact_headings == {ISSUES}
    assert calls[2] == LayoutOverrides(sentinels=False)  # the final render reproduces render 1, the one with fewer holes (3 < 4)
    assert result.renders == 3 and result.measure is first and result.pdf_path == Path("/render-3.pdf")
    assert result.overrides == LayoutOverrides(sentinels=False) and result.report.renders == 3
    assert result.report.kit_state == "absent" and result.report.repairs == [] and result.report.kinds_used == []
    assert [left.page for left in result.report.left] == [5, 7, 4]  # largest free first, as the holes are served
    assert all("layout kit not ready" in left.reason for left in result.report.left)
    assert "Solutions That Define Success runs more than a page" in result.report.left[0].reason  # the mover does not end on page 6
    assert "Pricing needs 0.90 of a page, 0.60 free" in result.report.left[1].reason
    assert "Issues You Face" in result.report.left[2].reason and "reverted" in result.report.left[2].reason  # tried in render 2, which was worse
    assert result.report.pages[1] == PageOut(page=4, fill=0.55, sections=[OVERVIEW]) and len(result.report.pages) == 6
    assert result.report.wording == [] and result.report.declined == []


def test_layout_loop_stops_at_four() -> None:
    # Every measured render has two holes (the section that ends short and the one under it) and one section that fits;
    # the pass stops at three measured renders plus the final. Free fractions: one 0.70 + 0.50 = 1.20, two 0.70 + 0.40 = 1.10,
    # three 0.75 + 0.30 = 1.05 — strictly falling, so render 3 is kept outright (a tie would keep the earlier render).
    one = _measure([(0.95, (GLANCE,)), (0.50, (OVERVIEW,)), (0.30, (ISSUES,)), (0.95, (SOLUTIONS,)), (0.95, (PRICING,))],
                   {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.5)), ISSUES: (5, _y(0.3)), SOLUTIONS: (6, _y(0.95)), PRICING: (7, _y(0.95))}, first_page=3)
    two = _measure([(0.95, (GLANCE,)), (0.60, (OVERVIEW, ISSUES)), (0.30, (SOLUTIONS,)), (0.95, (PRICING,))],
                   {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.3)), ISSUES: (4, _y(0.6)), SOLUTIONS: (5, _y(0.3)), PRICING: (6, _y(0.95))}, first_page=3)
    three = _measure([(0.95, (GLANCE,)), (0.70, (OVERVIEW, ISSUES, SOLUTIONS)), (0.25, (PRICING,))],
                     {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.3)), ISSUES: (4, _y(0.5)), SOLUTIONS: (4, _y(0.7)), PRICING: (5, _y(0.25))}, first_page=3)
    render, calls = _scripted([one, two, three])
    result = _run(render)
    assert len(calls) == result.renders == result.report.renders == 4 == LIMITS.max_renders
    assert [c.sentinels for c in calls] == [True, True, True, False]
    assert [c.compact_headings for c in calls] == [None, {ISSUES}, {ISSUES, SOLUTIONS}, {ISSUES, SOLUTIONS}]
    # Equal hole counts: the render with the least free space wins (render 3), and its unapplied plan (Pricing) is not rendered.
    assert result.measure is three and [r.rung for r in result.report.repairs] == ["move_up", "move_up"]
    assert [left.page for left in result.report.left] == [5, 4]  # Pricing's own short page (0.75 free), then the Solutions hole
    assert "no section follows" in result.report.left[0].reason
    assert "Pricing" in result.report.left[1].reason and "render cap" in result.report.left[1].reason  # 0.25 + 0.017 <= 0.30 fits, never rendered
    # --layout off (Task 11's before/after): two renders, nothing repaired, every hole still measured and reported.
    render, calls = _scripted([one, two, three])
    off = _run(render, limits=replace(LIMITS, max_renders=2))
    assert len(calls) == off.renders == 2 and off.report.repairs == [] and [left.page for left in off.report.left] == [5, 4]


def test_glance_fit_escalates_levels_until_one_page() -> None:
    spilled = _measure([(0.98, (GLANCE,)), (0.12, (GLANCE,)), (0.90, (OVERVIEW,))], {GLANCE: (4, _y(0.12)), OVERVIEW: (5, _y(0.9))}, first_page=3)
    fits = _measure([(0.97, (GLANCE,)), (0.90, (OVERVIEW,))], {GLANCE: (3, _y(0.97)), OVERVIEW: (4, _y(0.9))}, first_page=3)
    calls: list[LayoutOverrides] = []

    def render(overrides):
        calls.append(overrides)
        return Path("/x.pdf"), fits if overrides.glance_fit_level >= 2 else spilled

    result = _run(render)
    assert [o.glance_fit_level for o in calls] == [0, 1, 2, 2] and [o.sentinels for o in calls] == [True, True, True, False]
    assert result.renders == 4 and result.overrides.glance_fit_level == 2 and result.report.left == []
    assert [(r.rung, r.page, r.detail) for r in result.report.repairs] == [
        ("glance_fit", 4, "level 1: out-of-scope pointer"), ("glance_fit", 4, "level 2: compact spacing")]
    assert result.report.wording == []  # the glance fit places no client-facing wording
    # No level closes the page: every render ties, the first (level 0) is kept, and the page is named with the levels tried.
    render, calls = _scripted([spilled])
    never = _run(render)
    assert [o.glance_fit_level for o in calls] == [0, 1, 2, 0] and never.renders == 4 and never.overrides.glance_fit_level == 0
    assert [left.page for left in never.report.left] == [4]
    assert "glance" in never.report.left[0].reason and "level 2" in never.report.left[0].reason
    assert "layout kit not ready" not in never.report.left[0].reason  # a kit cannot help the glance
    # With the fit switched off (--layout off) no level is tried, and the page says so rather than "up to level 0".
    render, calls = _scripted([spilled])
    off = _run(render, limits=replace(LIMITS, max_renders=2))
    assert [o.glance_fit_level for o in calls] == [0, 0] and "no fit level was tried" in off.report.left[0].reason
    # A glance that ends short is a hole too, but Overview never packs onto it: no repair, and the page says why.
    short = _measure([(0.50, (GLANCE,)), (0.90, (OVERVIEW,))], {GLANCE: (3, _y(0.5)), OVERVIEW: (4, _y(0.9))}, first_page=3)
    render, calls = _scripted([short])
    ended = _run(render)
    assert len(calls) == 2 and ended.report.repairs == []  # a fixed point after one measured render
    assert [(left.page, left.reason) for left in ended.report.left] == [(3, "glance page: Overview never packs onto the glance")]


def test_glance_fit_skips_level_one_through_the_loop() -> None:
    """P69 through the loop: with one Out of scope bullet the steps are levels 2 and 3, so a glance that fits only at the
    lower chart cap is fitted inside the four renders; with two bullets level 1 comes first and level 3 is out of reach."""
    spilled = _measure([(0.98, (GLANCE,)), (0.12, (GLANCE,)), (0.90, (OVERVIEW,))], {GLANCE: (4, _y(0.12)), OVERVIEW: (5, _y(0.9))}, first_page=3)
    fits = _measure([(0.97, (GLANCE,)), (0.90, (OVERVIEW,))], {GLANCE: (3, _y(0.97)), OVERVIEW: (4, _y(0.9))}, first_page=3)
    calls: list[LayoutOverrides] = []

    def render(overrides):
        calls.append(overrides)
        return Path("/x.pdf"), fits if overrides.glance_fit_level >= 3 else spilled

    one_bullet = {GLANCE: "Summary.\n\n**Out of scope**\n\n- Hosting is excluded."}
    result = _run(render, one_bullet)
    assert [o.glance_fit_level for o in calls] == [0, 2, 3, 3] and result.report.left == []
    assert [(r.rung, r.detail) for r in result.report.repairs] == [("glance_fit", "level 2: compact spacing"), ("glance_fit", "level 3: lower chart cap")]
    calls.clear()
    two_bullets = {GLANCE: "Summary.\n\n**Out of scope**\n\n- Hosting is excluded.\n- Training is excluded."}
    result = _run(render, two_bullets)
    assert [o.glance_fit_level for o in calls] == [0, 1, 2, 0] and result.overrides.glance_fit_level == 0  # never fitted
    assert "level 2" in result.report.left[0].reason


def test_report_names_why_each_page_was_left() -> None:
    """The reasons beyond the glance's: a section that continues past a mid-section hole, the section that would fit if the
    render cap allowed, and one set to pack in the kept render that still starts its page."""
    # Pricing runs three pages and its middle page is short (a figure jumped); the Executive Summary would fit under its end.
    middle = _measure([(0.95, (GLANCE,)), (0.90, (OVERVIEW,)), (0.98, (PRICING,)), (0.50, (PRICING,)), (0.60, (PRICING,)), (0.30, (EXEC,))],
                      {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.9)), PRICING: (7, _y(0.6)), EXEC: (8, _y(0.3))}, first_page=3)
    render, _ = _scripted([middle])
    result = _run(render, limits=replace(LIMITS, max_renders=2))
    reasons = {left.page: left.reason for left in result.report.left}
    assert sorted(reasons) == [6, 7, 8] and all(reason.endswith("; layout kit not ready") for reason in reasons.values())
    assert reasons[6].startswith("Pricing continues onto page 7")  # the hole is inside Pricing: nothing follows it to move up
    assert reasons[7].startswith("Executive Summary (0.30 of a page) would move up; the render cap was reached")
    assert reasons[8].startswith("no section follows")
    # Issues (0.30 of a page) fits under Overview's page. Not yet packed: it would move up; set to pack in the kept render
    # and still starting page 5: the page says that instead.
    stuck = _measure([(0.95, (GLANCE,)), (0.55, (OVERVIEW,)), (0.30, (ISSUES,)), (0.95, (SOLUTIONS,))],
                     {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.55)), ISSUES: (5, _y(0.30)), SOLUTIONS: (6, _y(0.95))}, first_page=3)
    hole = next(h for h in find_holes(stuck) if h.page == 4)
    options = dict(kit=None, tried_glance=0, planned=[], applied=[])
    assert _left_reason(hole, stuck, LayoutOverrides(), **options) == (
        "Issues You Face (0.30 of a page) would move up; the render cap was reached; layout kit not ready")
    assert _left_reason(hole, stuck, LayoutOverrides(compact_headings={ISSUES}), **options) == (
        "Issues You Face was set to pack but still starts page 5; layout kit not ready")


def test_existing_kinds_are_the_marker_kinds_in_document_order() -> None:
    texts = {GLANCE: "Summary.\n\n<!-- chart:investment -->\n\n**Assumptions**\n\n- Kickoff.",
             ISSUES: "No chart here.", PRICING: "Intro.\n\n<!-- chart:phases -->\n\n| a |\n\n<!-- chart:hours -->\n\n<!-- chart:phases -->"}
    assert _existing_kinds(texts) == ["investment", "phases", "hours"]  # once each, in the order they print
    assert _existing_kinds({}) == [] and _existing_kinds({ISSUES: "Text mentioning <!-- chart:cone --> inline."}) == []
    first = _measure([(0.95, (GLANCE,))], {GLANCE: (3, _y(0.95))}, first_page=3)
    render, _ = _scripted([first])
    assert _run(render, texts).report.kinds_used == ["investment", "phases", "hours"]
