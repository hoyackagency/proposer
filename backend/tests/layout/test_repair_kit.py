"""Task 9: the kit rungs of the repair planner — the ladder per hole class, budgets, variety, stale spans."""

import dataclasses
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.layout.registry as registry
import app.services.layout.repair as repair
from app.services.layout.holes import LIMITS, find_holes
from app.services.layout.kit import ChartCandidate, Declined, FillerSection, LayoutKit, PullLine, RiskRow, TightenedSection, _cells
from app.services.layout.measure import PAGE_BODY_BOTTOM_IN, PAGE_BODY_TOP_IN, LayoutMeasure, PageFill, SectionEnd
from app.services.layout.overrides import LayoutOverrides
from app.services.layout.registry import ChartKind
from app.services.layout.repair import (BUDGET_SPENT, FILLER_BUDGET, KIND_USED, LEFT_LARGE, LEFT_MEDIUM, LEFT_SMALL, NO_CANDIDATE, NO_FIT,
                                        SECTION_HAS_FIGURE, TIGHTEN_BUDGET, TIGHTEN_SHORT, plan_repairs,
                                        CHARTS_OFF, GRAPH_TRIED, LADDER, LABELLED_BUDGET, SHORT_LADDER, SPANS_TIGHTENED,
                                        TEXT_RULE, Repair, run_layout_pass, NOT_DRAWN, RESIZE_DETAIL, Stretched)

GLANCE, OV, ISS, SOL, EXP, SCOPE, PRICING, EXEC = ("Engagement at a Glance", "Overview & Objectives", "Issues You Face",
                                                  "Solutions That Define Success", "Relevant Experience",
                                                  "Scope Limitations (Phase 1)", "Pricing", "Executive Summary")
BODY = PAGE_BODY_BOTTOM_IN - PAGE_BODY_TOP_IN                     # 9.4 in of body per page
SPAN = "Human approval precedes every ERP posting."
# The bound Markdown per section, chart marker lines kept: today's glance and Pricing charts are three kinds.
TEXTS = {GLANCE: "| Total price | $36,000 |\n\n<!-- chart:investment -->",
         OV: "overview " * 200, ISS: "issues " * 200,
         SOL: (SPAN + " The queue shows the source page beside each value. ") * 20,
         EXP: "- **Acme**: intake", SCOPE: "- Hosting is excluded.",
         PRICING: "| Milestone | Hours |\n| --- | ---: |\n| M1 | 30 |\n\n<!-- chart:phases -->\n\n<!-- chart:hours -->",
         EXEC: "summary " * 100}
DRAFT_RAW = {"overview_objectives": "o", "issues_you_face": "i", "solutions_that_define_success": "s",
             "scope_limitations": [], "pricing": "p", "executive_summary": "e", "adversarial_estimate_notes": []}
IMG = SimpleNamespace(title="Retyping falls from 40 to 12 hours a week", caption="Each segment is a milestone's share of the total investment.", alt="", svg="<svg/>")


def build_measure(spans, page_count=None) -> LayoutMeasure:
    """spans: (heading, first_page, last_page, end_y_in) in document order. Every section starts at the top of its first
    page (nothing packs); pages 1-3 are the full cover, TOC and version history."""
    last_page = max(span[2] for span in spans)
    pages = []
    for page in range(1, last_page + 1):
        on_page = [s for s in spans if s[1] <= page <= s[2]]
        ending = [s for s in on_page if s[2] == page]
        full = not ending or any(s[2] > page for s in on_page)
        fill = 1.0 if full else round((ending[-1][3] - PAGE_BODY_TOP_IN) / BODY, 3)
        pages.append(PageFill(page=page, fill=fill, sections=tuple(s[0] for s in on_page)))
    return LayoutMeasure(page_count=page_count or last_page, pages=tuple(pages),
                         sections=tuple(SectionEnd(heading=s[0], page=s[2], y_in=s[3]) for s in spans))


def spill(end_y: float) -> LayoutMeasure:
    """Solutions runs from page 6 onto page 7 and ends there at end_y: 7.5 → fill 0.718 (free 0.282, small);
    6.0 → 0.559 (free 0.441, medium); 3.5 → 0.293 (free 0.707, large); 2.5 → 0.186 (free 0.814, large). No other page
    is a hole, and no next section fits the free space (Relevant Experience is 8.45 in tall: 0.899 + 0.017 > 0.814), so
    rung 1 never fires."""
    return build_measure([(OV, 4, 4, 9.6), (ISS, 5, 5, 9.5), (SOL, 6, 7, end_y), (EXP, 8, 8, 9.2), (SCOPE, 9, 9, 9.0),
                          (PRICING, 10, 10, 9.7), (EXEC, 11, 11, 8.0)])


def kind(key, sections, footprint, *, renderer="d3", priority=1):
    return ChartKind(key=key, label=key, tier=1, data_source="proposal_content", fits_sections=sections, renderer=renderer, data_schema=None,
                     min_density=None, footprint=footprint, action_title_template="{title}", claim="test", priority=priority)


REAL_FIGURE_HTML = repair.figure_html
REAL_REGISTRY = dict(registry.REGISTRY)   # captured at import, before the autouse `controlled` fixture swaps it; test_layout_pass_with_kit.py imports it
REG = {"kpi_before_after": kind("kpi_before_after", (ISS, SOL), "quarter"),
       "gate": kind("gate", (OV,), "quarter", renderer="table"),
       "cf": kind("cf", (ISS, SOL), "quarter", renderer="table", priority=2),
       "halfmap": kind("halfmap", (SOL,), "half", renderer="table"),
       "risk_heatmap": kind("risk_heatmap", ("How we manage risk",), "half"),
       "register": kind("register", ("How we manage risk",), "quarter", renderer="table", priority=2),
       "cadence": kind("cadence", ("How we run the engagement",), "quarter", renderer="table"),
       "phases": kind("phases", (PRICING,), "quarter"), "hours": kind("hours", (PRICING,), "quarter"),
       "investment": kind("investment", (GLANCE,), "quarter")}


@pytest.fixture(autouse=True)
def controlled(monkeypatch):
    monkeypatch.setattr(registry, "REGISTRY", REG)
    monkeypatch.setattr(repair, "figure_html", lambda candidate, kind, images:
                        f'<svg class="{kind.key}"><title>{candidate.title or kind.label}</title></svg>')   # the figure body Task 5 wraps


def cand(section, kind, **kw) -> ChartCandidate:
    return ChartCandidate(section=section, kind=kind, **kw)


def kit(**parts) -> LayoutKit:
    images = parts.pop("images", {"kpi_before_after": IMG, "risk_heatmap": IMG})
    return LayoutKit(draft_hash="x", **parts).model_copy(update={"images": images})


def tightened(section, ratio) -> TightenedSection:
    return TightenedSection(section=section, text="tight " * int(len(TEXTS[section]) * ratio / 6), must_keep=[])


def plan(measure, k, *, include_charts=True, state=None, overrides=None, seed=0, texts=TEXTS, **kw):
    return plan_repairs(measure, k, draft_raw=DRAFT_RAW, section_texts=texts, include_charts=include_charts, limits=LIMITS,
                        seed=seed, state=state or repair.initial_state(texts), overrides=overrides or LayoutOverrides(), **kw)


def test_small_hole_takes_quarter_chart_else_pull_line() -> None:
    line = PullLine(section=SOL, text="Slow is smooth and smooth is fast.")
    overrides, repairs, declined = plan(spill(7.5), kit(candidates=[cand(SOL, "kpi_before_after")], pull_lines=[line]))
    assert [(r.rung, r.kind, r.hole.page, r.hole.cls) for r in repairs] == [("chart", "kpi_before_after", 7, "small")]
    (insert,) = overrides.inserts
    assert (insert.heading, insert.kind, insert.wording) == (SOL, "kpi_before_after", IMG.caption)
    assert repairs[0].wording == IMG.title + "\n" + IMG.caption
    assert insert.html.startswith('<svg class="kpi_before_after">')   # a body, never a <figure>: _parse_markdown wraps, numbers and captions it
    overrides, repairs, declined = plan(spill(7.5), kit(pull_lines=[line]))                  # no candidate: the pull line serves
    assert [(r.rung, r.wording) for r in repairs] == [("pull_line", line.text)]
    assert overrides.inserts[0].html == '<div class="pull-line">Slow is smooth and smooth is fast.</div>'
    assert overrides.inserts[0].kind is None and Declined(item=f"page 7 ({SOL})", reason=NO_CANDIDATE) in declined
    assert repairs[0].detail == GRAPH_TRIED.format(reason=NO_CANDIDATE) == "graph tried: no chart candidate for this section"
    _, repairs, _ = plan(spill(7.5), kit(pull_lines=[line]), include_charts=False)
    assert repairs[0].detail == GRAPH_TRIED.format(reason=CHARTS_OFF)
    assert plan(spill(7.5), None)[1:] == ([], [])   # no kit: the plan ends after rung 1 and declines nothing (Task 6's `declined == []` pins hold)


def test_medium_hole_prefers_chart_then_tightened() -> None:
    overrides, repairs, _ = plan(spill(6.0), kit(candidates=[cand(SOL, "kpi_before_after")], tightened=[tightened(SOL, 0.5)]))
    assert [(r.rung, r.kind) for r in repairs] == [("chart", "kpi_before_after")] and overrides.replaces == []
    # Solutions measures 9.4 + 5.25 = 14.65 in with 5.25 in on the hole page: half the text frees 7.3 in and removes the spill
    overrides, repairs, _ = plan(spill(6.0), kit(tightened=[tightened(SOL, 0.5)]))
    assert [r.rung for r in repairs] == ["tightened"]
    assert overrides.replaces[0].heading == SOL and overrides.replaces[0].wording.startswith("tight ")
    # 70% frees 4.4 in: the spill stays, the hole is left and says why
    overrides, repairs, declined = plan(spill(6.0), kit(tightened=[tightened(SOL, 0.7)]))
    assert repairs == [] and overrides.replaces == []
    assert [d.reason for d in declined if d.item == f"page 7 ({SOL})"][-3:] == [NO_CANDIDATE, TIGHTEN_SHORT, LEFT_MEDIUM]


def test_large_hole_prefers_tightened_then_chart_then_filler() -> None:
    risks = [RiskRow(risk=f"Risk {i}", likelihood="Medium", impact="High", mitigation="Weekly review") for i in range(3)]
    filler = FillerSection(key="risk_management", heading="How we manage risk", text="risk " * 130, risks=risks)
    half = cand(SOL, "halfmap", rows=[{"a": "b"}], title="Three capabilities land in two milestones")
    # The controlled kinds have no height_px, so each h below is its class fraction (design §9 call 26's fallback).
    # spill(3.5): free 0.707 (large), so §5.4's window is [0.707 - 0.25, 0.707] = [0.457, 0.707]: the half (0.50) fits, the quarter
    # (0.25) and the full (1.00) do not. Solutions measures 9.4 + 2.75 = 12.15 in with 2.75 in on the hole page; the 70% text (ratio
    # 0.699 after _plain_text_for_layout) frees 12.15 x 0.301 = 3.66 in >= 2.75 in and pulls the spill back, so the large ladder takes
    # it before the half chart that would also fit.
    overrides, repairs, _ = plan(spill(3.5), kit(candidates=[half], tightened=[tightened(SOL, 0.7)], fillers=[filler]))
    assert [r.rung for r in repairs] == ["tightened"] and overrides.inserts == [] and overrides.filler is None
    # Without the tightened text the chart rung serves the same hole: halfmap passes the large rung's filter (half, full) and the
    # window; kpi_before_after is a quarter, filtered out (and under the window's 0.457 floor besides). Budget: 3 of 5 charts used.
    overrides, repairs, _ = plan(spill(3.5), kit(candidates=[half, cand(SOL, "kpi_before_after")], fillers=[filler]))
    assert [(r.rung, r.kind) for r in repairs] == [("chart", "halfmap")]                     # a quarter kind never serves a large hole
    # spill(2.5): free 0.814, window [0.564, 0.814], no class fraction fits, so the filler serves. Its text costs (650 + 260) / 3300 =
    # 0.276 of a page (len("risk " * 130) plus SECTION_HEADING_UNITS over PAGE_UNIT_CAPACITY), leaving 0.814 - 0.276 = 0.538 >= 0.50:
    # the half heat map (priority 1, h = its class fraction 0.50 here) fits under it. At spill(3.5) 0.707 - 0.276 = 0.431 leaves room
    # for the controlled quarter register only; the real heat map's computed h, (320 + 32) / 902 = 0.390, would fit there too.
    overrides, repairs, _ = plan(spill(2.5), kit(fillers=[filler]))
    assert [(r.rung, r.kind) for r in repairs] == [("filler", "risk_heatmap")]
    assert (overrides.filler.after_heading, overrides.filler.heading) == (SOL, "How we manage risk")
    assert repair.PROPOSED_LABEL in overrides.filler.html and "<svg" not in overrides.filler.html
    assert [(i.heading, i.kind, i.html) for i in overrides.inserts] == [("How we manage risk", "risk_heatmap", '<svg class="risk_heatmap"><title>risk_heatmap</title></svg>')]  # the filler's figure: its own numbered insert (the stub prints kind.label = key)
    assert overrides.filler.wording.startswith("How we manage risk\n" + repair.PROPOSED_LABEL + "\n")
    overrides, repairs, _ = plan(spill(2.5), kit(fillers=[filler]), include_charts=False)
    assert repairs[0].kind is None and overrides.inserts == [] and "<svg" not in overrides.filler.html


def test_pull_line_never_on_medium_or_large() -> None:
    line = PullLine(section=SOL, text="Slow is smooth and smooth is fast.")
    for end_y, left in ((6.0, LEFT_MEDIUM), (2.5, LEFT_LARGE)):
        overrides, repairs, declined = plan(spill(end_y), kit(pull_lines=[line]))
        assert repairs == [] and overrides.inserts == []
        assert declined[-1] == Declined(item=f"page 7 ({SOL})", reason=left)


def test_table_caption_is_the_registry_action_title(monkeypatch) -> None:
    """Spec §5.4 / A4: a table's caption is the action title registry code fills from its rows (registry.action_title), never the
    kit's title, so the caption's number is the table's row count. Real registry: commitments carries its schema, template and height."""
    monkeypatch.setattr(registry, "REGISTRY", REAL_REGISTRY)
    # Executive Summary ends at 7.5 in on page 10: fill (7.5 - 0.75) / 9.4 = 0.718, free 0.282 (small), window [0.032, 0.282]; no section follows
    exec_hole = build_measure([(OV, 4, 4, 9.6), (ISS, 5, 5, 9.5), (SOL, 6, 6, 9.4), (EXP, 7, 7, 9.2), (SCOPE, 8, 8, 9.0),
                               (PRICING, 9, 9, 9.7), (EXEC, 10, 10, 7.5)])
    rows = [{"what": "Discovery report", "by_when": "Week 3", "milestone": "M1"}, {"what": "Pilot live for one team", "by_when": "Week 9", "milestone": "M2"},
            {"what": "Handover pack", "by_when": "Week 12", "milestone": "M3"}]
    # three rows: 48 + 22 x 3 + 32 = 146 px = 0.162 of the 902 px body, a quarter inside the window
    overrides, repairs, _ = plan(exec_hole, kit(candidates=[cand(EXEC, "commitments", rows=rows, title="Three promises")]))
    assert [(r.rung, r.kind, r.hole.page) for r in repairs] == [("chart", "commitments", 10)]
    (insert,) = overrides.inserts
    assert insert.kind == "commitments" and insert.wording == "3 commitments, each tied to a milestone"


def test_one_added_per_section() -> None:
    k = kit(candidates=[cand(SOL, "kpi_before_after")], pull_lines=[PullLine(section=SOL, text="Slow is smooth and smooth is fast.")])
    state, overrides = repair.initial_state(TEXTS), LayoutOverrides()
    overrides, _, _ = plan(spill(7.5), k, state=state, overrides=overrides)                # plan_repairs returns a new LayoutOverrides (Task 6 Step 8)
    _, repairs, declined = plan(spill(7.5), k, state=state, overrides=overrides)           # the hole is still there after the render
    assert repairs == [] and len(overrides.inserts) == 1 and state.added_per_section == {SOL: 1}
    assert [d.reason for d in declined if d.item == f"page 7 ({SOL})"][-2:] == [SECTION_HAS_FIGURE, LEFT_SMALL]


def test_two_tightened_max_one_filler_max() -> None:
    mediums = build_measure([(OV, 4, 5, 6.0), (ISS, 6, 7, 6.0), (SOL, 8, 9, 6.0), (PRICING, 10, 10, 9.7), (EXEC, 11, 11, 9.0)])
    _, repairs, declined = plan(mediums, kit(tightened=[tightened(OV, 0.5), tightened(ISS, 0.5), tightened(SOL, 0.5)]))
    assert [(r.rung, r.hole.section) for r in repairs] == [("tightened", OV), ("tightened", ISS)]
    assert Declined(item=f"page 9 ({SOL})", reason=TIGHTEN_BUDGET) in declined
    larges = build_measure([(OV, 4, 5, 2.5), (ISS, 6, 7, 2.5), (PRICING, 8, 8, 9.7), (EXEC, 9, 9, 9.0)])
    fillers = [FillerSection(key="engagement_cadence", heading="How we run the engagement", text="cadence " * 130,
                             rows=[{"meeting": "Weekly status", "frequency": "Weekly", "attendees": "Acme, Hoyack"}]),
               FillerSection(key="phase_gates", heading="Phase gates", text="gate " * 130, rows=[{"phase": "M1"}])]
    overrides, repairs, declined = plan(larges, kit(fillers=fillers))
    assert [(r.rung, r.hole.section) for r in repairs] == [("filler", OV)] and overrides.filler.after_heading == OV
    assert Declined(item=f"page 7 ({ISS})", reason=FILLER_BUDGET) in declined


def test_repair_stale_spans_keep_prose() -> None:
    overrides, repairs, _ = plan(spill(7.5), kit(candidates=[cand(SOL, "kpi_before_after", replaces=[SPAN])]))
    assert overrides.remove_spans == {SOL: [SPAN]} and repairs[0].detail == "replaces 1 span"
    edited = "Human approval precedes every posting."                                        # the owner edited the sentence
    overrides, repairs, _ = plan(spill(7.5), kit(candidates=[cand(SOL, "kpi_before_after", replaces=[edited])]))
    assert overrides.remove_spans == {} and len(overrides.inserts) == 1
    assert repairs[0].detail == "adds; prose kept (replaced spans no longer match)"
    overrides, _, _ = plan(spill(7.5), kit(candidates=[cand(SOL, "kpi_before_after", replaces=[SPAN, edited])]))
    assert overrides.remove_spans == {}                                                      # all or nothing, never half a swap


def test_kinds_not_repeated_within_document() -> None:
    printed = build_measure([(OV, 4, 4, 9.6), (ISS, 5, 5, 7.5), (SOL, 6, 6, 7.5), (PRICING, 7, 7, 7.5), (EXEC, 8, 8, 9.0)])
    k = kit(candidates=[cand(ISS, "kpi_before_after"), cand(SOL, "kpi_before_after"), cand(PRICING, "phases")])
    _, repairs, declined = plan(printed, k)
    assert [(r.hole.section, r.kind) for r in repairs] == [(ISS, "kpi_before_after")]
    assert Declined(item=f"candidate kpi_before_after ({SOL})", reason=KIND_USED) in declined
    assert Declined(item=f"candidate phases ({PRICING})", reason=KIND_USED) in declined      # printed today in Pricing


def test_filler_figure_is_gated_like_the_chart_rung(monkeypatch) -> None:
    """Ruling P32: the filler's figure needs budget left and rows that pass the kind's schema; without them the filler text still
    goes in, with no figure and no exception."""
    monkeypatch.setattr(registry, "REGISTRY", REAL_REGISTRY)
    meetings = [{"meeting": f"Meeting {i}", "frequency": "Weekly", "attendees": "Acme, Hoyack"} for i in range(3)]

    def filler(rows) -> FillerSection:
        return FillerSection(key="engagement_cadence", heading="How we run the engagement", text="cadence " * 130, rows=rows)

    overrides, repairs, _ = plan(spill(2.5), kit(fillers=[filler(meetings)]))                    # the control: it fits and is drawn
    assert [(r.rung, r.kind) for r in repairs] == [("filler", "cadence")] and len(overrides.inserts) == 1
    spent = repair.initial_state(TEXTS)
    spent.charts_total = 5
    overrides, repairs, _ = plan(spill(2.5), kit(fillers=[filler(meetings)]), state=spent)       # five charts already: no figure
    assert [(r.rung, r.kind, r.detail) for r in repairs] == [("filler", None, "engagement_cadence; without figure")] and overrides.inserts == []
    assert overrides.filler.heading == "How we run the engagement"
    overrides, repairs, _ = plan(spill(2.5), kit(fillers=[filler([{"meeting": "Weekly status"}])]))   # rows that fail the schema
    assert [(r.rung, r.kind) for r in repairs] == [("filler", None)] and overrides.inserts == [] and overrides.filler is not None


def test_overlapping_spans_fail_the_swap() -> None:
    """Ruling P33: each span is removed once from a working copy before the next is tried, so overlapping spans fail."""
    texts = {**TEXTS, SOL: "Alpha beta gamma delta."}
    for spans, kept in ((["Alpha beta gamma", "gamma delta."], False), (["Alpha beta", "gamma delta."], True)):
        overrides, repairs, _ = plan_repairs(spill(7.5), kit(candidates=[cand(SOL, "kpi_before_after", replaces=spans)]), draft_raw=DRAFT_RAW,
                                             section_texts=texts, include_charts=True, limits=LIMITS, seed=0, state=repair.initial_state(texts),
                                             overrides=LayoutOverrides())
        assert (overrides.remove_spans == {SOL: spans}) is kept and len(overrides.inserts) == 1
        assert repairs[0].detail == ("replaces 2 spans" if kept else "adds; prose kept (replaced spans no longer match)")


def test_a_second_candidate_of_a_drawn_kind_is_not_drawn() -> None:
    """Ruling P34: resolve_kit draws the first candidate of a kind; a later one in another section has no image of its own."""
    k = kit(candidates=[cand(ISS, "kpi_before_after"), cand(SOL, "kpi_before_after", replaces=[SPAN])])
    overrides, repairs, declined = plan(spill(7.5), k)                                           # a Solutions-only hole
    assert repairs == [] and overrides.remove_spans == {} and overrides.inserts == []
    assert Declined(item=f"candidate kpi_before_after ({SOL})", reason=repair.NOT_DRAWN) in declined
    issues_hole = build_measure([(OV, 4, 4, 9.6), (ISS, 5, 5, 7.5), (SOL, 6, 6, 9.4)])
    assert [(r.hole.section, r.kind) for r in plan(issues_hole, k)[1]] == [(ISS, "kpi_before_after")]


def test_tightened_declines_say_why() -> None:
    """P86: a section that does not run onto the hole page, and one already replaced, each get their own truthful reason."""
    single = build_measure([(OV, 4, 4, 6.0), (ISS, 5, 5, 9.5), (SOL, 6, 6, 9.4)])              # Overview ends a single page short: no spill
    _, repairs, declined = plan(single, kit(tightened=[tightened(OV, 0.5)]))
    assert repairs == [] and Declined(item=f"page 4 ({OV})", reason=repair.NO_SPILL) in declined
    assert repair.TIGHTEN_SHORT not in [d.reason for d in declined if d.item == f"page 4 ({OV})"]
    k, state = kit(tightened=[tightened(SOL, 0.5)]), repair.initial_state(TEXTS)
    overrides, repairs, _ = plan(spill(6.0), k, state=state)
    assert [r.rung for r in repairs] == ["tightened"]
    _, repairs, declined = plan(spill(6.0), k, state=state, overrides=overrides)               # the hole is still there after the render
    assert repairs == [] and Declined(item=f"page 7 ({SOL})", reason=repair.ALREADY_REPLACED) in declined


def test_empty_fillers_skip_the_rung_without_a_decline() -> None:
    """P86: no filler in the kit means no FILLER_BUDGET decline, even with the budget spent; the hole keeps LEFT_LARGE."""
    state = repair.initial_state(TEXTS)
    state.fillers = 1
    _, repairs, declined = plan(spill(2.5), kit(), state=state)
    assert repairs == [] and FILLER_BUDGET not in [d.reason for d in declined]
    assert declined[-1] == Declined(item=f"page 7 ({SOL})", reason=LEFT_LARGE)


def test_a_section_that_moves_up_takes_no_kit_figure_in_the_same_plan(monkeypatch) -> None:
    """F5 (the reviewer's scenario): Overview ends page 4 at fill 0.55 (hole A, medium, free 0.45); Issues stands alone on page 5 at
    fill 0.35 (hole B, large, free 0.65); Solutions runs pages 6-7. Without a kit the plan moves Issues up onto page 4 and page 5
    goes (design §5.3: removing the page is the best outcome). With a ready kit holding a half-page figure for Issues, the plan must
    not also add that figure to Issues: it was sized to Issues alone on page 5, and Issues plus the figure would overflow page 4."""
    monkeypatch.setitem(REG, "isshalf", kind("isshalf", (ISS,), "half", renderer="table"))
    measure = build_measure([(OV, 4, 4, PAGE_BODY_TOP_IN + 0.55 * BODY), (ISS, 5, 5, PAGE_BODY_TOP_IN + 0.35 * BODY),
                             (SOL, 6, 7, 9.6), (EXP, 8, 8, 9.6), (SCOPE, 9, 9, 9.6), (PRICING, 10, 10, 9.7), (EXEC, 11, 11, 9.6)])
    without = plan(measure, None)
    assert [(r.rung, r.hole.page) for r in without[1]] == [("move_up", 4)] and without[0].compact_headings >= {ISS}
    k = kit(candidates=[cand(ISS, "isshalf", rows=[{"a": "b"}], title="Issues at a glance")])
    overrides, repairs, declined = plan(measure, k)
    assert [(r.rung, r.hole.page, r.hole.section) for r in repairs] == [("move_up", 4, OV)]
    assert overrides.inserts == [] and ISS in overrides.compact_headings
    assert Declined(item=f"page 5 ({ISS})", reason=repair.MOVES_UP) in declined


def test_filler_wording_is_what_prints(monkeypatch) -> None:
    monkeypatch.setattr(registry, "REGISTRY", REAL_REGISTRY)
    meetings = [{"meeting": f"Meeting {i}", "frequency": "Weekly", "attendees": "Acme, Hoyack"} for i in range(3)]
    filler = FillerSection(key="engagement_cadence", heading="How we run the engagement", text="cadence " * 130, rows=meetings)
    _, repairs, _ = plan(spill(2.5), kit(fillers=[filler]), include_charts=False)
    assert repairs[0].wording == "\n".join(["How we run the engagement", repair.PROPOSED_LABEL, filler.text]) and " | " not in repairs[0].wording
    assert repairs[0].target == "How we run the engagement"
    _, repairs, _ = plan(spill(2.5), kit(fillers=[filler]))                       # the cadence table is placed with the filler
    rows = "\n".join(" | ".join(_cells(m)) for m in meetings)
    assert repairs[0].kind == "cadence" and repairs[0].wording.endswith("\n" + rows)
    assert repairs[0].wording.count(" | ") == 3 * 2


RISKS = [RiskRow(risk=f"Vendor risk {i}", likelihood="Medium", impact="High", mitigation="Weekly review") for i in range(5)]


def risk_filler(n: int = 5) -> FillerSection:
    return FillerSection(key="risk_management", heading="How we manage risk", text="risk " * 130, risks=RISKS[:n])


def test_ladder_order_by_hole_class() -> None:
    assert LADDER == {"small": ("chart", "labelled_figure", "pull_line"), "medium": ("chart", "labelled_figure", "tighten"),
                      "large": ("tighten_removes_page", "chart", "labelled_figure", "filler")}
    assert SHORT_LADDER == {"small": ("chart", "pull_line"), "medium": ("chart",), "large": ("chart",)} and LIMITS.max_labelled == 2


def test_medium_hole_places_a_labelled_risk_figure(monkeypatch) -> None:
    """Spec §3.1 P6: no chart candidate, no tightened text, a 5-risk filler -> the register prints alone under the proposed label.
    spill(6.0): free 0.441, window [0.191, 0.441]; risk_register h = (48 + 5 x 22 + 32 + 24) / 902 = 0.237."""
    monkeypatch.setattr(registry, "REGISTRY", REAL_REGISTRY)
    state = repair.initial_state(TEXTS)
    overrides, repairs, _ = plan(spill(6.0), kit(fillers=[risk_filler()], images={}), state=state)
    (r,) = repairs
    assert (r.rung, r.kind, r.detail) == ("labelled_figure", "risk_register", "risk figure (proposed approach)")
    (insert,) = overrides.inserts
    assert insert.heading == SOL and insert.kind == "risk_register" and overrides.filler is None
    assert insert.html.startswith(f'<p class="proposed-label">{repair.PROPOSED_LABEL}</p>') and 'class="risk_register"' in insert.html
    assert insert.wording == "5 risks, each with a mitigation"                                     # the figcaption
    assert r.wording.startswith(repair.PROPOSED_LABEL + "\n5 risks, each with a mitigation\n") and len(r.wording.splitlines()) == 7
    assert (state.labelled, state.used_filler_figures, state.charts_total, state.added_per_section[SOL]) == (1, {"risk_management"}, 1, 1)
    # With its drawing available, the heat map (priority 1; h = (320 + 32 + 24) / 902 = 0.417) is preferred.
    _, repairs, _ = plan(spill(6.0), kit(fillers=[risk_filler()], images={"risk_heatmap": IMG}))
    assert [(r.rung, r.kind) for r in repairs] == [("labelled_figure", "risk_heatmap")]


def test_four_risks_place_no_labelled_figure(monkeypatch) -> None:
    monkeypatch.setattr(registry, "REGISTRY", REAL_REGISTRY)
    _, repairs, declined = plan(spill(6.0), kit(fillers=[risk_filler(4)], images={}))
    assert repairs == [] and Declined(item=f"page 7 ({SOL})", reason="risk figure needs 5 risks (4 given)") in declined


def test_labelled_budget_and_a_filler_figure_prints_once(monkeypatch) -> None:
    monkeypatch.setattr(registry, "REGISTRY", REAL_REGISTRY)
    spent = repair.initial_state(TEXTS)
    spent.labelled = 2
    _, repairs, declined = plan(spill(6.0), kit(fillers=[risk_filler()], images={}), state=spent)
    assert repairs == [] and Declined(item=f"page 7 ({SOL})", reason=LABELLED_BUDGET) in declined
    state = repair.initial_state(TEXTS)
    overrides, repairs, _ = plan(spill(6.0), kit(fillers=[risk_filler()], images={}), state=state)
    assert [r.rung for r in repairs] == ["labelled_figure"]
    # The same section then becomes a large hole: the filler's prose still goes in, its figure never prints twice.
    overrides, repairs, _ = plan(spill(2.5), kit(fillers=[risk_filler()], images={}), state=state, overrides=overrides)
    assert [(r.rung, r.kind, r.detail) for r in repairs] == [("filler", None, "risk_management; without figure")]


def test_budget_counts_kit_charts_only(monkeypatch) -> None:
    """D2: the glance and Pricing charts do not count. With investment, phases and hours printed, five kit charts are placed
    before BUDGET_SPENT (eight above 30 pages)."""
    for key, section in (("exp_t", EXP), ("scope_t", SCOPE), ("exec_t", EXEC)):
        monkeypatch.setitem(REG, key, kind(key, (section,), "quarter", renderer="table"))
    spans = [(OV, 4, 4, 7.5), (ISS, 5, 5, 7.5), (SOL, 6, 6, 7.5), (EXP, 7, 7, 7.5), (SCOPE, 8, 8, 7.5), (PRICING, 9, 9, 9.7), (EXEC, 10, 10, 7.5)]
    cands = [cand(OV, "gate", rows=[{"a": "b"}], title="g"), cand(ISS, "kpi_before_after"), cand(SOL, "cf", rows=[{"a": "b"}], title="c"),
             *(cand(s, k, rows=[{"a": "b"}], title=k) for k, s in (("exp_t", EXP), ("scope_t", SCOPE), ("exec_t", EXEC)))]
    state = repair.initial_state(TEXTS)
    assert (state.used_kinds, state.charts_total) == ({"investment", "phases", "hours"}, 0)
    _, repairs, declined = plan(build_measure(spans), kit(candidates=cands), state=state)
    assert [r.kind for r in repairs] == ["gate", "kpi_before_after", "cf", "exp_t", "scope_t"] and state.charts_total == 5
    assert Declined(item=f"page 10 ({EXEC})", reason=BUDGET_SPENT) in declined
    _, repairs, _ = plan(build_measure(spans, page_count=31), kit(candidates=cands))
    assert len(repairs) == 6


def test_lmi_shaped_state_places_kit_charts_and_left_names_the_budget() -> None:
    """Four engine markers (LMI) no longer starve the kit; when the cap is reached, left says so."""
    texts = {**TEXTS, PRICING: "<!-- chart:cone -->\n\n<!-- chart:heatmap -->\n\n<!-- chart:timeline -->"}
    three = build_measure([(OV, 4, 4, 7.5), (ISS, 5, 5, 7.5), (SOL, 6, 6, 7.5), (PRICING, 7, 7, 9.7), (EXEC, 8, 8, 9.0)])
    cands = [cand(OV, "gate", rows=[{"a": "b"}], title="g"), cand(ISS, "kpi_before_after"), cand(SOL, "cf", rows=[{"a": "b"}], title="c")]
    state = repair.initial_state(texts)
    assert state.used_kinds == {"investment", "cone", "heatmap", "timeline"} and state.charts_total == 0
    _, repairs, declined = plan(three, kit(candidates=cands), texts=texts, state=state)
    assert [r.kind for r in repairs] == ["gate", "kpi_before_after", "cf"] and BUDGET_SPENT not in [d.reason for d in declined]
    result = run_layout_pass(lambda overrides: (Path("/x.pdf"), three), kit=kit(candidates=cands), kit_state="ready", draft_raw=DRAFT_RAW,
                             section_texts=texts, include_charts=True, page_count_hint=0, seed=0, limits=replace(LIMITS, max_charts=2))
    assert {left.page: left.reason for left in result.report.left}[6] == "no rung closed a small hole: the chart budget is spent"


def test_table_restating_the_sections_own_figure_is_placed() -> None:
    """Spec §3.5 item 2: placement compares a table's text rules against the section's own hits."""
    row = [{"a": "$3.9 million in commissions"}]
    texts = {**TEXTS, SOL: TEXTS[SOL] + "The agency earns $3.9 million in commissions."}
    _, repairs, _ = plan(spill(7.5), kit(candidates=[cand(SOL, "cf", rows=row, title="c")]), texts=texts)
    assert [(r.rung, r.kind) for r in repairs] == [("chart", "cf")]
    _, repairs, declined = plan(spill(7.5), kit(candidates=[cand(SOL, "cf", rows=row, title="c")]))   # the section never states it
    assert repairs == [] and Declined(item=f"candidate cf ({SOL})", reason=TEXT_RULE) in declined


def test_omitted_kind_declines_with_its_reason() -> None:
    k = kit(candidates=[cand(SOL, "kpi_before_after")], images={}).model_copy(
        update={"omitted": {"kpi_before_after": "the engagement schedule is unavailable"}})
    _, repairs, declined = plan(spill(7.5), k)
    assert repairs == [] and Declined(item=f"candidate kpi_before_after ({SOL})", reason="the engagement schedule is unavailable") in declined
    _, _, declined = plan(spill(7.5), kit(candidates=[cand(SOL, "kpi_before_after")], images={}))
    assert Declined(item=f"candidate kpi_before_after ({SOL})", reason=repair.NOT_DRAWN) in declined


def test_span_swap_is_skipped_in_a_tightened_section() -> None:
    k = kit(candidates=[cand(SOL, "kpi_before_after", replaces=[SPAN])])
    state = repair.initial_state(TEXTS)
    overrides, repairs, _ = plan(spill(6.0), kit(tightened=[tightened(SOL, 0.5)]), state=state)   # tightened first
    overrides, repairs, _ = plan(spill(7.5), k, state=state, overrides=overrides)
    assert overrides.remove_spans == {} and repairs[0].detail == SPANS_TIGHTENED
    state = repair.initial_state(TEXTS)
    overrides, _, _ = plan(spill(7.5), k, state=state)                                            # the chart first
    assert overrides.remove_spans == {SOL: [SPAN]}
    overrides, repairs, _ = plan(spill(6.0), kit(candidates=k.candidates, tightened=[tightened(SOL, 0.5)]), state=state, overrides=overrides)
    assert [r.rung for r in repairs] == ["tightened"] and overrides.remove_spans == {}
    chart = Repair(find_holes(spill(7.5))[0], "chart", "replaces 1 span", "w", "kpi_before_after")
    assert repair._reported_detail(chart, overrides) == SPANS_TIGHTENED


def test_chart_cap_reads_the_kept_render() -> None:
    spans = [(OV, 4, 4, 9.6), (ISS, 5, 5, 9.5), (SOL, 6, 7, 7.5), (EXP, 8, 8, 9.2), (SCOPE, 9, 9, 9.0), (PRICING, 10, 10, 9.7), (EXEC, 11, 11, 8.0)]
    def full() -> repair.PassState:
        state = repair.initial_state(TEXTS)
        state.charts_total = 5
        return state
    k = kit(candidates=[cand(SOL, "kpi_before_after")])
    assert [r.rung for r in plan(build_measure(spans, page_count=31), k, state=full())[1]] == ["chart"]            # cap 8
    _, repairs, declined = plan(build_measure(spans, page_count=31), k, state=full(), kept_page_count=29)          # cap 5
    assert repairs == [] and Declined(item=f"page 7 ({SOL})", reason=BUDGET_SPENT) in declined


def test_short_mode_places_no_filler_or_labelled_figure(monkeypatch) -> None:
    monkeypatch.setattr(registry, "REGISTRY", REAL_REGISTRY)
    line = PullLine(section=SOL, text="Slow is smooth and smooth is fast.")
    k = kit(fillers=[risk_filler()], pull_lines=[line], images={})
    overrides, repairs, _ = plan(spill(7.5), k, short_bid=True)                       # small: the pull line, with its reason
    assert [r.rung for r in repairs] == ["pull_line"] and overrides.filler is None
    assert repairs[0].detail.startswith("graph tried: ") and all(insert.kind is None for insert in overrides.inserts)
    for measure, left in ((spill(6.0), LEFT_MEDIUM), (spill(2.5), LEFT_LARGE)):        # D3: no pull line in a medium or large hole
        overrides, repairs, declined = plan(measure, k, short_bid=True)
        assert repairs == [] and overrides.inserts == [] and overrides.filler is None
        assert declined[-1] == Declined(item=f"page 7 ({SOL})", reason=left)
    assert [r.rung for r in plan(spill(6.0), k)[1]] == ["labelled_figure"]
    # Through the loop: render 1 is the small hole, every later render (the pull line in) is clean, so render 2 is kept.
    result = run_layout_pass(lambda overrides: (Path("/x.pdf"), spill(9.5) if overrides.inserts else spill(7.5)), kit=k, kit_state="ready",
                             draft_raw=DRAFT_RAW, section_texts=TEXTS, include_charts=True, page_count_hint=0, seed=0, short_bid=True)
    assert [r.rung for r in result.report.repairs] == ["pull_line"]


STRETCH = dataclasses.replace(kind("pricing_bar", (PRICING,), "quarter"), height_px=150, stretch_px=(150, 420))
BAR_IMG = SimpleNamespace(title="Build is 54% of the $120,000 investment", alt="Four parts of the $120,000 investment.",
                          caption="Each segment is a milestone's share of the total investment.", svg='<svg height="150"/>', height=150)


def pricing_hole(free: float) -> LayoutMeasure:
    """Pricing ends on page 9 with `free` of the page left (0.53 is LMI p. 12's hole). No other page is a hole (Executive Summary
    on page 10 fills 0.771) and Executive Summary (0.77 of a page) never moves up, so rung 1 stays out of the way."""
    return build_measure([(OV, 4, 4, 9.6), (ISS, 5, 5, 9.5), (SOL, 6, 6, 9.4), (EXP, 7, 7, 9.2), (SCOPE, 8, 8, 9.0),
                          (PRICING, 9, 9, PAGE_BODY_TOP_IN + (1 - free) * BODY), (EXEC, 10, 10, 8.0)])


def drawing(calls: list):
    """A stub Redraw: records (kind, px) and answers BAR_IMG drawn at that height."""
    def redraw(kind: str, px: int):
        calls.append((kind, px))
        return SimpleNamespace(**{**vars(BAR_IMG), "svg": f'<svg height="{px}"/>', "height": px})
    return redraw


def test_a_053_hole_redraws_the_pricing_bar_at_its_target(monkeypatch) -> None:
    """§3.9 item 1: without a hook the 150 px bar (h 0.202) misses the window [0.28, 0.53]; with one it is drawn at 419 px
    (h 0.500), that drawing serves this insert only, and the section remembers the stretched chart."""
    monkeypatch.setitem(REG, "pricing_bar", STRETCH)
    monkeypatch.setattr(repair, "figure_html", REAL_FIGURE_HTML)
    k = kit(candidates=[cand(PRICING, "pricing_bar")], images={"pricing_bar": BAR_IMG})
    _, repairs, declined = plan(pricing_hole(0.53), k)
    assert repairs == [] and Declined(item=f"candidate pricing_bar ({PRICING})", reason=NO_FIT) in declined
    calls, state = [], repair.initial_state(TEXTS)
    overrides, repairs, _ = plan(pricing_hole(0.53), k, state=state, redraw=drawing(calls))
    assert calls == [("pricing_bar", 419)]
    assert [(r.rung, r.kind, r.hole.page, r.hole.cls) for r in repairs] == [("chart", "pricing_bar", 9, "medium")]
    (insert,) = overrides.inserts
    assert insert.html == '<svg height="419"/>' and k.images["pricing_bar"] is BAR_IMG
    assert 0.53 - 0.25 <= registry.height_fraction(STRETCH, None, title=BAR_IMG.title, px=419) <= 0.53
    assert state.stretched == {PRICING: Stretched("pricing_bar", 419, BAR_IMG.title)} and state.charts_total == 1
    _, repairs, declined = plan(pricing_hole(0.53), k, redraw=lambda kind, px: None)   # the hook could not draw
    assert repairs == [] and Declined(item=f"candidate pricing_bar ({PRICING})", reason=NOT_DRAWN) in declined


def test_resize_redraws_a_placed_bar_whose_page_stays_a_hole(monkeypatch) -> None:
    """Planned at 211 px in a 0.30 hole (h 0.269); the next render leaves page 9 at 0.53 free with the bar on it, so the bar's hole is
    0.53 + 0.269 = 0.799 and it is redrawn at the 420 px cap: one resize repair, the insert replaced in place, no chart counted.
    At the cap nothing can grow, so a later plan runs the ladder instead of redrawing."""
    monkeypatch.setitem(REG, "pricing_bar", STRETCH)
    monkeypatch.setattr(repair, "figure_html", REAL_FIGURE_HTML)
    k = kit(candidates=[cand(PRICING, "pricing_bar")], images={"pricing_bar": BAR_IMG})
    calls, state = [], repair.initial_state(TEXTS)
    first, repairs, _ = plan(pricing_hole(0.30), k, state=state, redraw=drawing(calls))
    assert calls == [("pricing_bar", 211)] and [r.rung for r in repairs] == ["chart"]
    second, repairs, _ = plan(pricing_hole(0.53), k, state=state, overrides=first, redraw=drawing(calls))
    assert calls == [("pricing_bar", 211), ("pricing_bar", 420)]
    assert [(r.rung, r.kind, r.hole.page, r.detail) for r in repairs] == [
        ("resize", "pricing_bar", 9, RESIZE_DETAIL.format(kind="pricing_bar", px=420, old=211))]
    assert [i.html for i in second.inserts] == ['<svg height="420"/>'] and first.inserts[0].html == '<svg height="211"/>'
    assert repairs[0].wording is None and state.charts_total == 1 and state.stretched[PRICING].px == 420
    _, repairs, declined = plan(pricing_hole(0.30), k, state=state, overrides=second, redraw=drawing(calls))
    assert len(calls) == 2 and "resize" not in [r.rung for r in repairs]
    assert Declined(item=f"page 9 ({PRICING})", reason=SECTION_HAS_FIGURE) in declined


def test_failed_stretch_is_drawn_once_per_kind_per_hole(monkeypatch) -> None:
    """A failed redraw cannot spend another draw on a second nomination of the same kind."""
    monkeypatch.setitem(REG, "pricing_bar", STRETCH)
    calls = []
    k = kit(candidates=[cand(PRICING, "pricing_bar"), cand(PRICING, "pricing_bar")], images={"pricing_bar": BAR_IMG})
    _, repairs, declined = plan(pricing_hole(0.53), k, redraw=lambda kind, px: calls.append((kind, px)))
    assert calls == [("pricing_bar", 419)] and repairs == []
    assert Declined(item=f"candidate pricing_bar ({PRICING})", reason=NOT_DRAWN) in declined


def test_failed_resize_keeps_the_original_insert_and_counters(monkeypatch) -> None:
    monkeypatch.setitem(REG, "pricing_bar", STRETCH)
    monkeypatch.setattr(repair, "figure_html", REAL_FIGURE_HTML)
    state, calls = repair.initial_state(TEXTS), []
    k = kit(candidates=[cand(PRICING, "pricing_bar")], images={"pricing_bar": BAR_IMG})
    first, _, _ = plan(pricing_hole(0.30), k, state=state, redraw=drawing(calls))
    second, repairs, declined = plan(pricing_hole(0.53), k, state=state, overrides=first, redraw=lambda kind, px: None)
    assert first.inserts == second.inserts and first.inserts[0] is second.inserts[0]
    assert state.stretched[PRICING].px == 211 and state.charts_total == state.added_per_section[PRICING] == 1
    assert repairs == [] and Declined(item=f"page 9 ({PRICING})", reason=NOT_DRAWN) in declined


def test_a_printed_phases_chart_spends_the_hours_kind() -> None:
    """Q1: a stored kit that nominates "hours" (kits before rc.3 were offered every kind) never prints it beside phases."""
    assert repair.initial_state({"Pricing": "Text.\n\n<!-- chart:phases -->\n"}).used_kinds == {"phases", "hours"}
    assert repair.initial_state({"Pricing": "Text."}).used_kinds == set()
