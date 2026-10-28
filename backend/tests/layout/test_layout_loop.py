"""Task 6: the render–measure–repair loop over a scripted render callable, and the export's layout report."""

import json
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader, PdfWriter

import app.services.document_service as docs
from app.services import charts
from app.services.engagement import GLANCE_HEADING
from app.services.layout.holes import LIMITS, find_holes
from app.services.layout.kit import FillerSection, LayoutKit, PullLine
from app.services.layout.measure import SENTINEL_PREFIX, measure_pdf
from app.services.layout.overrides import FillerInsert, LayoutOverrides
from app.services.layout.repair import (BUDGET_SPENT, CHART_SMALL, LAST_PAGE_SUFFIX, LEFT_CONTRACT, LEFT_FRONT, LEFT_NOT_LAST, LEFT_SECTIONLESS, LEFT_SMALL,
                                        NEVER_PLANNED, REPAGINATED_NOTE)
from app.services.layout.repair import PassState, Repair, _existing_kinds, _left_reason, plan_repairs, run_layout_pass
from app.services.layout.report import PageOut
from tests.layout.test_holes import GLANCE, ISSUES, OVERVIEW, PRICING, SCOPE, SOLUTIONS, _measure
from tests.layout.test_measure import _fake_pdf
from tests.layout.test_repair_rung1 import EXEC, _y
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401

needs_chromium = pytest.mark.skipif(charts.render.find_chromium() is None, reason="no Chromium")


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
    assert "Issues You Face" in result.report.left[2].reason and "was tried and reverted: that render had more holes" in result.report.left[2].reason  # render 2 had 4 holes to render 1's 3
    assert result.report.pages[1] == PageOut(page=4, fill=0.55, sections=[OVERVIEW]) and len(result.report.pages) == 6
    assert result.report.wording == [] and result.report.declined == []


def test_quality_counts_holes_on_first_page_of_continuing_section(monkeypatch) -> None:
    """A wrapped figure cannot conceal its original hole by moving to a new page."""
    first = _measure([(.68, (OVERVIEW,)), (.60, (ISSUES,))],
                     {OVERVIEW: (4, _y(.68)), ISSUES: (5, _y(.60))}, first_page=4)
    overflow = _measure([(.66, (OVERVIEW,)), (.48, (OVERVIEW,)), (.90, (ISSUES,))],
                        {OVERVIEW: (5, _y(.48)), ISSUES: (6, _y(.90))}, first_page=4)
    assert len(find_holes(first)) == 2 and len(find_holes(overflow)) == 1
    repair = Repair(find_holes(first)[0], "chart", "adds", "Example", "current_future")
    calls_to_plan = 0

    def plan(*args, **kwargs):
        nonlocal calls_to_plan
        calls_to_plan += 1
        return (LayoutOverrides(sentinels=True, compact_headings={ISSUES}), [repair], []) if calls_to_plan == 1 else (
            kwargs["overrides"], [], [])

    monkeypatch.setattr("app.services.layout.repair.plan_repairs", plan)
    render, calls = _scripted([first, overflow])
    result = _run(render)
    assert result.measure is first
    assert calls[-1] == LayoutOverrides(sentinels=False)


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
    assert [(r.rung, r.page, r.detail, r.planned_page, r.render) for r in result.report.repairs] == [
        ("glance_fit", 3, "level 2: compact spacing", 4, 2)]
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
    assert [(r.rung, r.detail) for r in result.report.repairs] == [("glance_fit", "level 3: lower chart cap")]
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
    assert reasons[7].startswith("move up: Executive Summary (0.30 of a page) would move up; the render cap was reached")
    assert reasons[8].startswith("move up: no section follows")
    # Issues (0.30 of a page) fits under Overview's page. Not packed in the kept render, it would move up if the cap allowed;
    # set to pack in the kept render and still starting page 5, the page says that instead.
    stuck = _measure([(0.95, (GLANCE,)), (0.55, (OVERVIEW,)), (0.30, (ISSUES,)), (0.95, (SOLUTIONS,))],
                     {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.55)), ISSUES: (5, _y(0.30)), SOLUTIONS: (6, _y(0.95))}, first_page=3)
    hole = next(h for h in find_holes(stuck) if h.page == 4)
    options = dict(kit=None, tried_glance=0, planned=[], applied=[])
    assert _left_reason(hole, stuck, LayoutOverrides(), **options) == (
        "move up: Issues You Face (0.30 of a page) would move up; the render cap was reached; layout kit not ready")
    assert _left_reason(hole, stuck, LayoutOverrides(compact_headings={ISSUES}), **options) == (
        "move up: the next section Issues You Face was set to pack but still starts page 5; layout kit not ready")


def test_reverted_reason_names_the_key_that_lost() -> None:
    """The kept render beat the one that carried the repair on the first key (holes), the second (free space), or neither (a tie):
    the page says which, never "more holes" when the hole count was not higher."""
    stuck = _measure([(0.95, (GLANCE,)), (0.55, (OVERVIEW,)), (0.30, (ISSUES,)), (0.95, (SOLUTIONS,))],
                     {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.55)), ISSUES: (5, _y(0.30)), SOLUTIONS: (6, _y(0.95))}, first_page=3)
    hole = next(h for h in find_holes(stuck) if h.page == 4)
    repair = Repair(hole=hole, rung="move_up", detail="Issues You Face packs onto page 4", wording=None, kind=None)
    kept = (3, 1.75)

    def reason(carried: tuple[int, float] | None) -> str:
        return _left_reason(hole, stuck, LayoutOverrides(), kit=None, tried_glance=0, planned=[repair], applied=[],
                            carried={id(repair): carried} if carried else {}, kept_key=kept)

    prefix = "move_up (Issues You Face packs onto page 4) was tried and reverted: "
    assert reason((4, 1.95)) == prefix + "that render had more holes; layout kit not ready"
    assert reason((3, 2.10)) == prefix + "that render left more free space; layout kit not ready"
    assert reason((3, 1.75)) == prefix + "that render was no better; layout kit not ready"
    assert reason(None) == "move_up (Issues You Face packs onto page 4) was tried and reverted; layout kit not ready"   # a caller without the keys


def test_existing_kinds_are_the_marker_kinds_in_document_order() -> None:
    texts = {GLANCE: "Summary.\n\n<!-- chart:investment -->\n\n**Assumptions**\n\n- Kickoff.",
             ISSUES: "No chart here.", PRICING: "Intro.\n\n<!-- chart:phases -->\n\n| a |\n\n<!-- chart:hours -->\n\n<!-- chart:phases -->"}
    assert _existing_kinds(texts) == ["investment", "phases", "hours"]  # once each, in the order they print
    assert _existing_kinds({}) == [] and _existing_kinds({ISSUES: "Text mentioning <!-- chart:cone --> inline."}) == []
    first = _measure([(0.95, (GLANCE,))], {GLANCE: (3, _y(0.95))}, first_page=3)
    render, _ = _scripted([first])
    assert _run(render, texts).report.kinds_used == ["investment", "phases", "hours"]


def _blank_pdf(path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    with open(path, "wb") as handle:
        writer.write(handle)


def test_final_toc_pages_match_final_render(standard_bound, fake_render, tmp_path, monkeypatch) -> None:
    """The final render prints the digits read from its predecessor; when the final's own pagination differs, one more
    render within the cap prints the corrected digits (Review Focus 4)."""
    s, p, _ = standard_bound
    printed: list[str] = []

    def fake_print(html_path, pdf_path):
        printed.append(html_path.read_text(encoding="utf-8"))
        _blank_pdf(pdf_path)

    monkeypatch.setattr(docs, "_render_html_to_pdf", fake_print)
    digits = iter([{"Pricing": 5}, {"Pricing": 6}, {"Pricing": 6}])  # read after pass 1, after the final, after the re-render
    monkeypatch.setattr(docs, "_extract_pdf_toc_pages", lambda path, headings=None: next(digits))
    captured = []
    record = docs.generate_pdf(s, p.id, force=True, output_dir=tmp_path / "pdf", persist=False, capture_print=captured.append)
    assert captured == [printed[-1]]
    assert len(printed) == 3
    assert "<td>6  Pricing</td><td></td>" in printed[0] and "<td>6  Pricing</td><td>5</td>" in printed[1] and "<td>6  Pricing</td><td>6</td>" in printed[2]
    assert SENTINEL_PREFIX in printed[0] and SENTINEL_PREFIX not in printed[1] and SENTINEL_PREFIX not in printed[2]
    layout = json.loads(record.check_report_json)["layout"]
    assert layout["renders"] == 3 and layout["repaginated"] is True and layout["note"] == REPAGINATED_NOTE
    printed.clear()
    digits = iter([{"Pricing": 5}, {"Pricing": 5}])  # digits stable: two renders, as today
    stable = docs.generate_pdf(s, p.id, force=True, output_dir=tmp_path / "pdf2", persist=False)
    assert len(printed) == 2
    assert json.loads(stable.check_report_json)["layout"]["repaginated"] is False


def test_toc_mismatch_at_the_render_cap_is_logged_not_rerendered(standard_bound, fake_render, tmp_path, monkeypatch, caplog) -> None:
    """The extra render that prints the final's own digits stays inside the cap: with the cap spent, the export keeps the
    digits it printed and says so in the log."""
    s, p, _ = standard_bound
    printed: list[str] = []

    def fake_print(html_path, pdf_path):
        printed.append(html_path.read_text(encoding="utf-8"))
        _blank_pdf(pdf_path)

    monkeypatch.setattr(docs, "_render_html_to_pdf", fake_print)
    digits = iter([{"Pricing": 5}, {"Pricing": 6}])
    monkeypatch.setattr(docs, "_extract_pdf_toc_pages", lambda path, headings=None: next(digits))
    with caplog.at_level("WARNING", logger="app.document_service"):
        record = docs.generate_pdf(s, p.id, force=True, output_dir=tmp_path / "pdf", persist=False, limits=replace(LIMITS, max_renders=2))
    assert len(printed) == 2 and "<td>6  Pricing</td><td>5</td>" in printed[1]  # the cap is two: no third render
    layout = json.loads(record.check_report_json)["layout"]
    assert layout["renders"] == 2 and layout["repaginated"] is True and layout["note"] == REPAGINATED_NOTE
    assert "render cap is spent" in caplog.text


def test_toc_digits_of_a_sentinel_render_are_corrected_by_its_dropped_pages(standard_bound, fake_render, tmp_path, monkeypatch) -> None:
    """P66: a sentinel can add an empty page that measure_pdf leaves out (dropped_pages, physical numbers), and the digits read
    from that render's PDF count it. The final render prints them corrected, so its own digits verify without a third render."""
    s, p, _ = standard_bound
    printed: list[str] = []

    def fake_print(html_path, pdf_path):
        printed.append(html_path.read_text(encoding="utf-8"))
        _blank_pdf(pdf_path)

    def toc(path, headings=None):
        if path.name.endswith(".draft.pdf"):  # the pass-1 render: physical pages, an empty page 5 among them
            return {"Overview & Objectives": 4, "Pricing": 7, "Executive Summary": 8}
        return {"Overview & Objectives": 4, "Pricing": 6, "Executive Summary": 7}  # the final render: no sentinels, no empty page

    def measured(path, sentinels):
        measure = measure_pdf(path, sentinels)
        return replace(measure, dropped_pages=(5,)) if sentinels else measure

    monkeypatch.setattr(docs, "_render_html_to_pdf", fake_print)
    monkeypatch.setattr(docs, "_extract_pdf_toc_pages", toc)
    monkeypatch.setattr(docs, "measure_pdf", measured)
    docs.generate_pdf(s, p.id, force=True, output_dir=tmp_path / "pdf", persist=False)
    assert len(printed) == 2  # the corrected digits equal the final render's own: no extra render
    assert "<td>2  Overview &amp; Objectives</td><td></td>" in printed[0]  # nothing is known before the first render
    # Pages before the dropped one are untouched; the ones after it move down by one.
    assert ("<td>2  Overview &amp; Objectives</td><td>4</td>" in printed[1] and "<td>6  Pricing</td><td>6</td>" in printed[1]
            and "<td>7  Executive Summary</td><td>7</td>" in printed[1])


def test_a_spilled_glance_is_a_spill_after_the_narrowing(tmp_path) -> None:
    """P19: the render measures with the full section map and narrows the measure to the sections the pass repairs afterwards.
    Measured with the narrowed map alone, the glance is the first key and its first page would carry no section, so its second
    page would read as a section's last page and the glance fit (spill only) would never fire on a real export."""
    markdown = ("# Proposal\n\n# Table of Contents\n\n# Document Version History\n\nv1\n\n# Engagement at a Glance\n\nBody.\n\n"
                "# Overview & Objectives\n\nBody.\n")
    overrides = LayoutOverrides(sentinels=True)
    narrow = docs._layout_sentinels(markdown, overrides)
    assert set(narrow.values()) == {GLANCE_HEADING, OVERVIEW}  # front matter is out
    full = docs._sentinel_map(markdown) | narrow
    assert set(full.values()) == {"Table of Contents", "Document Version History", GLANCE_HEADING, OVERVIEW}
    pdf = _fake_pdf(tmp_path / "glance.pdf", [
        [("Cover", 3.0)],                                                              # page 1: the cover
        [("Contents", 1.5), ("LAYOUTMARK-table-of-contents", 4.0), ("History", 5.0), ("LAYOUTMARK-document-version-history", 8.0)],
        [("Glance tables", 1.0), ("Glance chart", 9.9)],                               # page 3: the glance, full
        [("Glance tail", 1.2), ("LAYOUTMARK-engagement-at-a-glance", 2.0)],            # page 4: it spills; the glance ends here
        [("Overview body", 2.0), ("LAYOUTMARK-overview-objectives", 9.0)],
    ])
    measure = docs._narrow_measure(measure_pdf(pdf, full), set(narrow.values()))
    assert [page.sections for page in measure.pages] == [(), (), (GLANCE_HEADING,), (GLANCE_HEADING,), (OVERVIEW,)]
    assert [end.heading for end in measure.sections] == [GLANCE_HEADING, OVERVIEW] and measure.page_count == 5
    assert [(hole.page, hole.section, hole.origin) for hole in find_holes(measure)] == [(4, GLANCE_HEADING, "spill")]
    state = PassState(used_kinds=set(), added_per_section={}, tightened=0, fillers=0, charts_total=0)
    _, repairs, _ = plan_repairs(measure, None, draft_raw={}, section_texts={}, include_charts=True, limits=LIMITS, seed=7,
                                 state=state, overrides=overrides)
    assert [(r.hole.page, r.rung, r.detail) for r in repairs] == [(4, "glance_fit", "level 1: out-of-scope pointer")]
    alone = measure_pdf(pdf, narrow)  # what the narrowed map by itself would have measured
    assert alone.pages[2].sections == () and [hole.origin for hole in find_holes(alone)] == ["section_last"]


@needs_chromium
def test_export_without_kit_reports_absent(standard_bound, fake_render, monkeypatch, request) -> None:
    """Review Focus 5: no kit at all — the cover-only document renders with the break rules, rung 1 and the glance fit,
    and the report says kit_state absent with every page's fill and every left page's reason."""
    s, p, _ = standard_bound
    directory = Path(tempfile.mkdtemp(prefix="layout-pdf-", dir=Path(__file__).resolve().parent))  # snap Chromium cannot read /tmp
    request.addfinalizer(lambda: shutil.rmtree(directory, ignore_errors=True))
    monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
    renders: list[Path] = []
    real = docs._render_html_to_pdf
    monkeypatch.setattr(docs, "_render_html_to_pdf", lambda html_path, pdf_path: renders.append(pdf_path) or real(html_path, pdf_path))
    record = docs.generate_pdf(s, p.id, force=True, persist=False)
    layout = json.loads(record.check_report_json)["layout"]
    pages = docs._pdf_page_text(directory / record.storage_key)
    assert layout["kit_state"] == "absent" and 2 <= layout["renders"] == len(renders) <= LIMITS.max_renders
    assert [page["page"] for page in layout["pages"]] == list(range(1, len(pages) + 1))
    assert all(0.0 <= page["fill"] <= 1.0 for page in layout["pages"])
    assert layout["pages"][0]["sections"] == [] and layout["pages"][1]["sections"] == []  # the cover, the TOC page
    assert any(GLANCE_HEADING in page["sections"] for page in layout["pages"]) and any("Pricing" in page["sections"] for page in layout["pages"])
    assert layout["kinds_used"] == ["investment", "phases"]  # document order
    for left in layout["left"]:
        assert left["fill"] <= 0.75 and left["reason"]
        if left["scope"] == "front_matter":
            assert left["reason"] == LEFT_FRONT
        elif left["scope"] == "contract":
            assert left["reason"] in (LEFT_CONTRACT, LEFT_CONTRACT + LAST_PAGE_SUFFIX)
        else:
            assert ("layout kit not ready" in left["reason"] or "glance" in left["reason"]
                    or left["reason"] in (LEFT_SECTIONLESS, LEFT_NOT_LAST))
    assert all(SENTINEL_PREFIX not in page for page in pages)  # the final render carries no sentinel text
    assert [path.suffix for path in directory.iterdir()] == [".pdf"]  # the measured renders and the by-products are gone


def test_layout_key_and_toc_headings() -> None:
    """The key names the layout, not the measuring marks or the order a set was built in."""
    marked = LayoutOverrides(sentinels=True, compact_headings={ISSUES, SOLUTIONS}, glance_fit_level=2)
    final = LayoutOverrides(sentinels=False, compact_headings={SOLUTIONS, ISSUES}, glance_fit_level=2)
    assert docs._layout_key(marked) == docs._layout_key(final)
    assert docs._layout_key(LayoutOverrides()) != docs._layout_key(LayoutOverrides(compact_headings=set()))  # the estimate vs nothing packed
    assert docs._layout_key(final) != docs._layout_key(replace(final, glance_fit_level=3))
    assert docs._layout_key(final) != docs._layout_key(replace(final, compact_headings={ISSUES}))
    filler = FillerInsert(after_heading=PRICING, heading="Engagement cadence", html="<p>x</p>", wording="x")
    assert docs._layout_key(final) != docs._layout_key(replace(final, filler=filler))
    assert not hasattr(docs, "_toc_headings")  # rc.3 §3.13: a filler is no TOC row, so the TOC reads TOC_ITEMS alone


def test_extract_pdf_toc_pages_reads_the_headings_it_is_given(tmp_path) -> None:
    pdf = _fake_pdf(tmp_path / "toc.pdf", [[("Cover", 3.0)], [("Contents", 2.0)], [("Engagement cadence", 1.0), ("Text", 2.0)],
                                           [("Pricing", 1.0), ("Text", 2.0)]])
    assert docs._extract_pdf_toc_pages(pdf) == {PRICING: 4}  # TOC_ITEMS by default
    assert docs._extract_pdf_toc_pages(pdf, ["Engagement cadence", PRICING]) == {"Engagement cadence": 3, PRICING: 4}
    assert docs._extract_pdf_toc_pages(pdf, ["Appendices"]) == {}  # a heading the document does not print is left out


@needs_chromium
def test_export_fits_a_spilled_glance_on_a_real_render(standard_bound, monkeypatch, request) -> None:
    """A forced 420 px chart spills the shorter glance after the terms/support callouts were removed.

    Compact spacing (level 2) fits it on one page; the report names that kept level, Overview starts the next page,
    and the table of contents follows the actual PDF. One exclusion leaves level 1 nothing to gain.
    """
    s, p, _ = standard_bound
    monkeypatch.setattr(docs.design_tokens, "GLANCE_CHART_HEIGHT_PX", 420)
    monkeypatch.setattr(charts.render, "_default_dir", lambda: Path.home() / ".cache" / "proposer-chart-tests" / "layout-loop")  # snap Chromium
    directory = Path(tempfile.mkdtemp(prefix="layout-pdf-", dir=Path(__file__).resolve().parent))
    request.addfinalizer(lambda: shutil.rmtree(directory, ignore_errors=True))
    monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
    record = docs.generate_pdf(s, p.id, force=True, persist=False)
    layout = json.loads(record.check_report_json)["layout"]
    pdf = directory / record.storage_key
    pages = docs._pdf_page_text(pdf)
    assert [(r["rung"], r["detail"]) for r in layout["repairs"] if r["rung"] == "glance_fit"] == [
        ("glance_fit", "level 2: compact spacing")]
    assert not any("glance" in left["reason"] for left in layout["left"]) and layout["renders"] <= LIMITS.max_renders
    glance = next(index for index, text in enumerate(pages) if index >= 2 and GLANCE_HEADING in text)
    assert OVERVIEW in pages[glance + 1]  # the glance is one page
    toc_lines = (PdfReader(str(pdf)).pages[1].extract_text() or "").splitlines()
    printed = {match.group(1): int(match.group(2)) for match in (re.match(r"^(?:\d+\s+)?(.+?)\s+(\d+)$", line.strip()) for line in toc_lines) if match}
    assert docs._extract_pdf_toc_pages(pdf).items() <= printed.items() and printed[GLANCE_HEADING] == glance + 1  # the digits are the PDF's own


def test_left_reason_with_a_kit_follows_the_precedence() -> None:
    """Ruling P80: reverted, then the render-cap residual, then the kit rungs' LEFT_* text, then the rung-1 verdicts."""
    from app.services.layout.repair import LEFT_SMALL
    from app.services.layout.report import Declined
    stuck = _measure([(0.95, (GLANCE,)), (0.55, (OVERVIEW,)), (0.30, (ISSUES,)), (0.95, (SOLUTIONS,))],
                     {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.55)), ISSUES: (5, _y(0.30)), SOLUTIONS: (6, _y(0.95))}, first_page=3)
    hole = next(h for h in find_holes(stuck) if h.page == 4)
    left = [Declined(item="page 4 (Overview & Objectives)", reason=LEFT_SMALL)]
    options = dict(kit=SimpleNamespace(), tried_glance=0, planned=[], applied=[], declined=left)
    # Issues would fit under Overview if the cap allowed: that residual outranks the kit's LEFT text.
    assert _left_reason(hole, stuck, LayoutOverrides(), **options) == "move up: Issues You Face (0.30 of a page) would move up; the render cap was reached"
    # Set to pack and still starting page 5, rung 1 is not what stopped it: the kit rungs' own reason is the page's.
    assert _left_reason(hole, stuck, LayoutOverrides(compact_headings={ISSUES}), **options) == LEFT_SMALL
    # A hole inside a section: the delivered text names the continuation unless the kit rungs spoke.
    middle = _measure([(0.95, (GLANCE,)), (0.90, (OVERVIEW,)), (0.98, (PRICING,)), (0.50, (PRICING,)), (0.60, (PRICING,))],
                      {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.9)), PRICING: (7, _y(0.6))}, first_page=3)
    inside = next(h for h in find_holes(middle) if h.page == 6)
    quiet = dict(options, declined=[])
    assert _left_reason(inside, middle, LayoutOverrides(), **quiet) == "Pricing continues onto page 7"
    spoke = dict(options, declined=[Declined(item="page 6 (Pricing)", reason=LEFT_SMALL)])
    assert _left_reason(inside, middle, LayoutOverrides(), **spoke) == LEFT_SMALL


FILLER = "How we run the engagement"


def _pages_true(report) -> None:
    """Spec §3.2 P1 invariant: every repair's page is a page of the kept render that holds the repaired (or target) section."""
    by_page = {page.page: page.sections for page in report.pages}
    for r in report.repairs:
        assert r.section in by_page.get(r.page, []), (r.rung, r.page, r.section)


def test_repairs_are_numbered_on_the_kept_render() -> None:
    """Render 1: the glance spills (p3-4), Overview p5, Issues ends short on p6. A glance fit and a pull line are planned on it;
    render 2 shifts every page up by one and is kept. The report numbers both repairs on render 2, not on the planning render."""
    m1 = _measure([(0.98, (GLANCE,)), (0.12, (GLANCE,)), (0.95, (OVERVIEW,)), (0.70, (ISSUES,)), (0.95, (SOLUTIONS,))],
                  {GLANCE: (4, _y(0.12)), OVERVIEW: (5, _y(0.95)), ISSUES: (6, _y(0.70)), SOLUTIONS: (7, _y(0.95))}, first_page=3)
    m2 = _measure([(0.97, (GLANCE,)), (0.95, (OVERVIEW,)), (0.80, (ISSUES,)), (0.95, (SOLUTIONS,))],
                  {GLANCE: (3, _y(0.97)), OVERVIEW: (4, _y(0.95)), ISSUES: (5, _y(0.80)), SOLUTIONS: (6, _y(0.95))}, first_page=3)
    render, _ = _scripted([m1, m2])
    k = LayoutKit(draft_hash="x", pull_lines=[PullLine(section=ISSUES, text="Slow is smooth and smooth is fast.")])
    result = run_layout_pass(render, kit=k, kit_state="ready", draft_raw={}, section_texts={}, include_charts=True, page_count_hint=0, seed=7)
    assert [(r.rung, r.page, r.planned_page, r.render) for r in result.report.repairs] == [("glance_fit", 3, 4, 1), ("pull_line", 5, 6, 1)]
    assert result.report.declined and all(d.render == 1 for d in result.report.declined)
    _pages_true(result.report)


def test_move_up_is_reported_under_the_moved_section_without_a_page_number() -> None:
    one = _measure([(0.95, (GLANCE,)), (0.50, (OVERVIEW,)), (0.30, (ISSUES,)), (0.95, (SOLUTIONS,)), (0.95, (PRICING,))],
                   {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.5)), ISSUES: (5, _y(0.3)), SOLUTIONS: (6, _y(0.95)), PRICING: (7, _y(0.95))}, first_page=3)
    two = _measure([(0.95, (GLANCE,)), (0.60, (OVERVIEW, ISSUES)), (0.30, (SOLUTIONS,)), (0.95, (PRICING,))],
                   {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.3)), ISSUES: (4, _y(0.6)), SOLUTIONS: (5, _y(0.3)), PRICING: (6, _y(0.95))}, first_page=3)
    three = _measure([(0.95, (GLANCE,)), (0.70, (OVERVIEW, ISSUES, SOLUTIONS)), (0.25, (PRICING,))],
                     {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.3)), ISSUES: (4, _y(0.5)), SOLUTIONS: (4, _y(0.7)), PRICING: (5, _y(0.25))}, first_page=3)
    render, _ = _scripted([one, two, three])
    result = _run(render)
    assert [(r.page, r.section, r.detail) for r in result.report.repairs] == [
        (4, ISSUES, "Issues You Face (0.30 of a page) moves up under Overview & Objectives"),
        (4, SOLUTIONS, "Solutions That Define Success (0.30 of a page) moves up under Issues You Face")]
    assert not any(re.search(r"page \d", r.detail) for r in result.report.repairs)
    _pages_true(result.report)


def test_left_matches_declines_by_section_on_the_kept_render() -> None:
    """A LEFT decline recorded on render 1 for Scope at p9 is found for Scope at p8 on the kept render 2, which the cap (three
    renders) never planned."""
    m1 = _measure([(0.98, (GLANCE,)), (0.12, (GLANCE,)), (0.95, (OVERVIEW,)), (0.95, (ISSUES,)), (0.95, (SOLUTIONS,)), (0.95, (PRICING,)), (0.70, (SCOPE,))],
                  {GLANCE: (4, _y(0.12)), OVERVIEW: (5, _y(0.95)), ISSUES: (6, _y(0.95)), SOLUTIONS: (7, _y(0.95)), PRICING: (8, _y(0.95)), SCOPE: (9, _y(0.70))}, first_page=3)
    m2 = _measure([(0.97, (GLANCE,)), (0.95, (OVERVIEW,)), (0.95, (ISSUES,)), (0.95, (SOLUTIONS,)), (0.95, (PRICING,)), (0.70, (SCOPE,))],
                  {GLANCE: (3, _y(0.97)), OVERVIEW: (4, _y(0.95)), ISSUES: (5, _y(0.95)), SOLUTIONS: (6, _y(0.95)), PRICING: (7, _y(0.95)), SCOPE: (8, _y(0.70))}, first_page=3)
    render, _ = _scripted([m1, m2])
    result = run_layout_pass(render, kit=LayoutKit(draft_hash="x"), kit_state="ready", draft_raw={}, section_texts={}, include_charts=True,
                             page_count_hint=0, seed=7, limits=replace(LIMITS, max_renders=3))
    assert [(left.page, left.reason) for left in result.report.left] == [
        (8, NEVER_PLANNED.format(k=2, n=3) + "; " + LEFT_SMALL + ": no chart candidate for this section")]
    assert [(r.rung, r.page, r.planned_page) for r in result.report.repairs] == [("glance_fit", 3, 4)]


def test_never_planned_page_names_the_cap_and_what_was_placed() -> None:
    """Spec §3.2 P2: render 1 places a filler under Solutions (charts off), render 2 a pull line under Pricing, and render 3, kept
    and never planned, still leaves the filler's page 0.55 free. The reason names the cap and the filler, not the follower."""
    m1 = _measure([(0.95, (GLANCE,)), (0.95, (OVERVIEW,)), (0.95, (ISSUES,)), (0.30, (SOLUTIONS,)), (0.95, (SCOPE,)), (0.95, (PRICING,))],
                  {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.95)), ISSUES: (5, _y(0.95)), SOLUTIONS: (6, _y(0.30)), SCOPE: (7, _y(0.95)), PRICING: (8, _y(0.95))}, first_page=3)

    def with_filler(fill: float, pricing: float):
        return _measure([(0.95, (GLANCE,)), (0.95, (OVERVIEW,)), (0.95, (ISSUES,)), (fill, (SOLUTIONS, FILLER)), (0.95, (SCOPE,)), (pricing, (PRICING,))],
                        {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.95)), ISSUES: (5, _y(0.95)), SOLUTIONS: (6, _y(0.20)), FILLER: (6, _y(fill)),
                         SCOPE: (7, _y(0.95)), PRICING: (8, _y(pricing))}, first_page=3)

    render, _ = _scripted([m1, with_filler(0.60, 0.70), with_filler(0.45, 0.95)])
    k = LayoutKit(draft_hash="x", fillers=[FillerSection(key="engagement_cadence", heading=FILLER, text="cadence " * 130)],
                  pull_lines=[PullLine(section=PRICING, text="Slow is smooth and smooth is fast.")])
    result = run_layout_pass(render, kit=k, kit_state="ready", draft_raw={}, section_texts={}, include_charts=False, page_count_hint=0, seed=7)
    (left,) = result.report.left
    assert left.page == 6 and left.reason == (
        NEVER_PLANNED.format(k=3, n=4) + "; a filler (engagement_cadence) was placed here and the page is still 0.45 full"
        "; no rung closed a medium hole: charts are off for this proposal")
    assert "Pricing runs more than a page" not in left.reason
    assert [(r.rung, r.page, r.section) for r in result.report.repairs] == [("filler", 6, FILLER), ("pull_line", 8, PRICING)]
    assert [w.section for w in result.report.wording] == [FILLER, PRICING]
    _pages_true(result.report)


def test_budget_reason_reaches_left() -> None:
    """Spec §3.4 / §3.2 P2: the last hole decline that is not NO_FIT is carried into the LEFT reason."""
    m = _measure([(0.95, (GLANCE,)), (0.70, (OVERVIEW,)), (0.95, (ISSUES,))],
                 {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.70)), ISSUES: (5, _y(0.95))}, first_page=3)
    render, _ = _scripted([m])
    result = run_layout_pass(render, kit=LayoutKit(draft_hash="x"), kit_state="ready", draft_raw={}, section_texts={}, include_charts=True,
                             page_count_hint=0, seed=7, limits=replace(LIMITS, max_charts=0))
    assert [(left.page, left.reason) for left in result.report.left] == [(4, "no rung closed a small hole: the chart budget is spent")]


@pytest.mark.parametrize("cap", [1, 2])
def test_chart_small_keeps_applicable_budget_after_a_filler_changes_the_page_tail(monkeypatch, cap) -> None:
    """LMI A5: a budget refusal can precede a successful prose filler, so no LEFT decline exists for the chart's section.
    Only the actual kept figure count can substantiate that refusal; a discarded insertion must not spend its budget."""
    from app.services.layout.report import Declined

    first = _measure([(0.30, (OVERVIEW,)), (0.95, (ISSUES,))],
                     {OVERVIEW: (4, _y(0.30)), ISSUES: (5, _y(0.95))}, first_page=4)
    second = _measure([(0.50, (OVERVIEW,)), (0.95, (ISSUES,))],
                      {OVERVIEW: (4, _y(0.50)), ISSUES: (5, _y(0.95))}, first_page=4)
    kept = _measure([(0.637, (OVERVIEW, FILLER)), (0.95, (ISSUES,))],
                    {OVERVIEW: (4, _y(0.50)), FILLER: (4, _y(0.637)), ISSUES: (5, _y(0.95))}, first_page=4)
    calls = 0

    def plan(measure, kit, *, overrides, **kw):
        nonlocal calls
        calls += 1
        hole = find_holes(measure)[0]
        if calls == 1:
            return replace(overrides), [Repair(hole, "labelled_figure", "risk figure", None, "risk_register", height=0.26)], []
        return replace(overrides), [Repair(hole, "filler", "engagement_cadence; without figure", "cadence", None, target=FILLER)], [
            Declined(item=f"page 4 ({OVERVIEW})", reason=BUDGET_SPENT)]

    monkeypatch.setattr("app.services.layout.repair.plan_repairs", plan)
    render, _ = _scripted([first, second, kept])
    result = run_layout_pass(render, kit=LayoutKit(draft_hash="x"), kit_state="ready", draft_raw={}, section_texts={},
                             include_charts=True, page_count_hint=0, seed=7, limits=replace(LIMITS, max_charts=cap))
    assert result.measure is kept
    assert [(r.rung, r.section) for r in result.report.repairs] == [("labelled_figure", OVERVIEW), ("filler", FILLER)]
    assert [(d.reason, d.render) for d in result.report.declined] == [(BUDGET_SPENT, 2)]
    assert result.report.left[0].reason == CHART_SMALL.format(h=0.26, free=0.363) + ("; " + BUDGET_SPENT if cap == 1 else "")


def test_chart_small_does_not_borrow_a_budget_decline_from_a_discarded_later_render(monkeypatch) -> None:
    from app.services.layout.report import Declined

    def pages(fill):
        return _measure([(fill, (OVERVIEW,)), (0.95, (ISSUES,))],
                        {OVERVIEW: (4, _y(fill)), ISSUES: (5, _y(0.95))}, first_page=4)

    first, kept, worse = pages(0.30), pages(0.65), pages(0.50)
    calls = 0

    def plan(measure, kit, *, overrides, **kw):
        nonlocal calls
        calls += 1
        hole = find_holes(measure)[0]
        if calls == 1:
            return replace(overrides), [Repair(hole, "chart", "adds", None, "pricing_bar", height=0.26)], []
        if calls == 2:
            return replace(overrides), [Repair(hole, "tightened", "shorter text", "text", None)], []
        return replace(overrides), [], [Declined(item=f"page 4 ({OVERVIEW})", reason=BUDGET_SPENT)]

    monkeypatch.setattr("app.services.layout.repair.plan_repairs", plan)
    render, _ = _scripted([first, kept, worse])
    result = run_layout_pass(render, kit=LayoutKit(draft_hash="x"), kit_state="ready", draft_raw={}, section_texts={},
                             include_charts=True, page_count_hint=0, seed=7, limits=replace(LIMITS, max_charts=1, max_renders=5))
    assert result.measure is kept and [r.rung for r in result.report.repairs] == ["chart"]
    assert [(d.reason, d.render) for d in result.report.declined] == [(BUDGET_SPENT, 3)]
    assert result.report.left[0].reason == CHART_SMALL.format(h=0.26, free=0.35)


@pytest.mark.parametrize("plans, expected", [
    ([{(OVERVIEW, 0): BUDGET_SPENT}], BUDGET_SPENT),
    ([{(OVERVIEW, 0): BUDGET_SPENT}, {(OVERVIEW, 0): None}], None),
    ([{(OVERVIEW, 1): BUDGET_SPENT}], None),
    ([{(ISSUES, 0): BUDGET_SPENT}], None),
])
def test_chart_small_uses_latest_budget_for_its_section_and_continuation_page(plans, expected) -> None:
    measure = _measure([(0.60, (OVERVIEW,)), (0.95, (ISSUES,))],
                       {OVERVIEW: (4, _y(0.60)), ISSUES: (5, _y(0.95))}, first_page=4)
    hole = find_holes(measure)[0]
    figure = Repair(hole, "chart", "adds", None, "pricing_bar", height=0.26)
    reason = _left_reason(hole, measure, LayoutOverrides(), kit=LayoutKit(draft_hash="x"), tried_glance=0,
                          planned=[figure], applied=[figure], placed=[(figure, 4)], budget_plans=plans)
    assert reason == CHART_SMALL.format(h=0.26, free=0.40) + ("; " + expected if expected else "")


def test_left_reports_front_matter_contract_and_unrepairable_body_pages() -> None:
    """Spec §3.6: sectionless pages after the cover are reported by position. A run-on section's first page is reported as body.
    A page with less than 0.25 free is not reported."""
    m = _measure([(0.30, ()), (0.52, ()), (0.95, (GLANCE,)), (0.50, (OVERVIEW,)), (0.95, (OVERVIEW,)), (0.40, ()),
                  (0.95, (EXEC,)), (0.69, ()), (0.80, ()), (0.11, ())],
                 {GLANCE: (3, _y(0.95)), OVERVIEW: (5, _y(0.95)), EXEC: (7, _y(0.95))})
    render, _ = _scripted([m])
    result = _run(render)
    assert [(left.page, left.scope, left.reason, left.fill) for left in result.report.left] == [
        (2, "front_matter", LEFT_FRONT, 0.52), (4, "body", LEFT_NOT_LAST, 0.5), (6, "body", LEFT_SECTIONLESS, 0.4),
        (8, "contract", LEFT_CONTRACT, 0.69), (10, "contract", LEFT_CONTRACT + LAST_PAGE_SUFFIX, 0.11)]
    assert result.report.repairs == [] and result.report.declined == []


def test_final_render_that_paginates_differently_is_flagged() -> None:
    kept = _measure([(0.95, (GLANCE,)), (0.95, (OVERVIEW,))], {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(0.95))}, first_page=3)
    shorter = replace(kept, page_count=3)

    def render(overrides):
        return Path("/x.pdf"), kept if overrides.sentinels else shorter

    result = _run(render)
    assert result.final_measure is shorter and result.report.repaginated is True and result.report.note == REPAGINATED_NOTE
    same = _run(lambda overrides: (Path("/x.pdf"), kept))
    assert same.report.repaginated is False and same.report.note is None
    # page_count already leaves out dropped pages (measure.py:126-130): a kept render that dropped page 5 and a final render
    # with the same count did not repaginate.
    dropped = replace(kept, page_count=4, dropped_pages=(5,))
    final = replace(kept, page_count=4)
    held = _run(lambda overrides: (Path("/x.pdf"), dropped if overrides.sentinels else final))
    assert held.report.repaginated is False and held.report.note is None


@pytest.mark.parametrize("first_rung", ["chart", "labelled_figure"])
@pytest.mark.parametrize("max_renders", [3, 4])
def test_residual_hole_uses_the_latest_kept_figure_height(monkeypatch, first_rung, max_renders) -> None:
    """F6: a kept resize supersedes its placement height, including a labelled placement."""
    import app.services.layout.repair as repair_module

    def pages(fill):
        return _measure([(0.95, (GLANCE,)), (fill, (OVERVIEW,)), (0.95, (ISSUES,))],
                        {GLANCE: (3, _y(0.95)), OVERVIEW: (4, _y(fill)), ISSUES: (5, _y(0.95))}, first_page=3)

    measures = [pages(0.70), pages(0.71), pages(0.72)]
    planned = []

    def plan(measure, kit, *, overrides, **kw):
        rung, height = (first_rung, 0.15) if not planned else ("resize", 0.25)
        placed = Repair(find_holes(measure)[0], rung, "sized figure", None, "pricing_bar", height=height)
        planned.append(placed)
        return replace(overrides), [placed], []

    monkeypatch.setattr(repair_module, "plan_repairs", plan)
    render, _ = _scripted(measures)
    result = run_layout_pass(render, kit=LayoutKit(draft_hash="x"), kit_state="ready", draft_raw={}, section_texts={},
                             include_charts=True, page_count_hint=0, seed=7, limits=replace(LIMITS, max_renders=max_renders))
    expected_rungs = [first_rung, "resize"] if max_renders == 4 else [first_rung]
    height, free = (0.25, 0.28) if max_renders == 4 else (0.15, 0.29)
    assert [r.rung for r in result.report.repairs] == expected_rungs
    assert result.report.left[0].reason == CHART_SMALL.format(h=height, free=free)
    _pages_true(result.report)

@pytest.mark.parametrize('chopped_kept', [False, True])
def test_final_print_capture_scans_kept_insert_not_discarded(standard_bound, fake_render, tmp_path, monkeypatch, chopped_kept):
    """Production print conversion + final capture + scanner, with a scripted kit insertion/resize decision."""
    from app.services.charts.render import ChartImage
    from app.services.layout.overrides import SectionInsert
    from app.services.layout.report import LayoutReport
    from scripts.render_samples import PrintCapture
    from scripts.layout_before_after import kept_label_cuts

    session, proposal, _ = standard_bound
    capture = PrintCapture(tmp_path / 'proof')
    printed = []
    def printer(html_path, pdf_path):
        printed.append(html_path.read_text())
        _blank_pdf(pdf_path)
    monkeypatch.setattr(docs, '_render_html_to_pdf', printer)
    # Stable pagination here; final TOC rerender capture is tested independently above.
    monkeypatch.setattr(docs, '_extract_pdf_toc_pages', lambda *a, **kw: {})
    def draw(spec):
        text = 'discarde' if spec['title'] == 'discarded readiness' else ('launc' if chopped_kept else 'launch readiness')
        return ChartImage('phase_gate', f'<svg><text>{text}</text></svg>', tmp_path/'x.png', spec['title'], '', '')
    def layout(render, **kwargs):
        discarded = capture.render(draw, {'title':'discarded readiness'})
        kept = capture.render(draw, {'title':'launch readiness'})
        render(LayoutOverrides(inserts=[SectionInsert(SOLUTIONS, discarded.svg, 'Discarded figure', 'phase_gate')]))
        overrides = LayoutOverrides(inserts=[SectionInsert(SOLUTIONS, kept.svg, 'Kept figure', 'phase_gate')])
        pdf, measure = render(overrides)
        report = LayoutReport(kit_state='ready', renders=2, pages=[], repairs=[], declined=[], kinds_used=['phase_gate'],left=[],wording=[])
        return SimpleNamespace(overrides=overrides, pdf_path=pdf, measure=measure, report=report, renders=2)
    monkeypatch.setattr(docs, 'run_layout_pass', layout)
    docs.generate_pdf(session, proposal.id, force=True, persist=False, output_dir=tmp_path/'pdf', capture_print=capture.keep)
    assert (capture.out/'kept-print.html').read_text() == printed[-1]
    assert 'discarde' in printed[0] and 'discarde' not in printed[-1]
    assert json.loads((capture.out/'chart_specs.json').read_text()) == [{'title':'launch readiness'}]
    assert bool(kept_label_cuts(capture.out)) is chopped_kept
