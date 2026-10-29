"""Task 9: run_layout_pass with a kit — the report's wording, charts off, non-ready kits, Upwork masking, export plumbing."""

import re
import pytest
from pathlib import Path
from types import SimpleNamespace

from pypdf import PdfWriter

import app.services.document_service as docs
import app.services.layout.registry as registry
import app.services.layout.repair as repair
from app.services import charts
from app.services.export_check.model import CheckReport
from app.services.layout.holes import LIMITS
from app.services.layout.kit import ChartCandidate, Declined, LayoutKit, PullLine, TightenedSection
from app.services.layout.registry import variety_seed
from app.services.layout.repair import CHART_SMALL, CHARTS_OFF, NO_FIT, TEXT_RULE, run_layout_pass
from app.services.layout.report import PlacedWording
from tests.layout.test_repair_kit import (DRAFT_RAW, EXEC, EXP, IMG, ISS, OV, PRICING, REAL_REGISTRY, SCOPE, SOL, TEXTS,  # noqa: F401  (controlled is autouse)
                                          build_measure, cand, controlled, kit, plan, spill, REAL_FIGURE_HTML, REG, STRETCH, BAR_IMG, drawing, pricing_hole)
from tests.layout.test_measure import needs_chromium, pdf_dir  # noqa: F401
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401

LINE = "Slow is smooth and smooth is fast."
CLEAN = spill(9.5)                                   # Solutions ends at 9.5 in: fill 0.93, no hole anywhere
TODAY = ["investment", "phases", "hours"]            # the marker kinds of TEXTS, in document order


def scripted(tmp_path, *measures):
    """A render for run_layout_pass: records each overrides, answers the measures in order (the last repeats) and
    writes a stub where the PDF would be."""
    calls = []

    def render(overrides):
        calls.append(overrides)
        path = tmp_path / f"pass-{len(calls)}.pdf"
        path.write_bytes(b"%PDF-1.4 stub")
        return path, measures[min(len(calls) - 1, len(measures) - 1)]

    return render, calls


def run(render, k, **kw):
    args = dict(kit=k, kit_state="ready", draft_raw=DRAFT_RAW, section_texts=TEXTS, include_charts=True, page_count_hint=11, seed=0)
    args.update(kw)
    return run_layout_pass(render, **args)


def test_report_lists_placed_wording_verbatim(tmp_path) -> None:
    render, calls = scripted(tmp_path, spill(7.5), CLEAN)
    result = run(render, kit(pull_lines=[PullLine(section=SOL, text=LINE)]))
    assert result.report.kit_state == "ready" and result.renders <= LIMITS.max_renders
    assert result.report.wording == [PlacedWording(rung="pull_line", section=SOL, text=LINE)]
    assert [(r.rung, r.page, r.section) for r in result.report.repairs] == [("pull_line", 7, SOL)]
    assert result.report.kinds_used == TODAY and any(o.inserts and o.inserts[0].wording == LINE for o in calls)


def test_pass_respects_include_charts_off(tmp_path) -> None:
    render, calls = scripted(tmp_path, spill(7.5), CLEAN)
    result = run(render, kit(candidates=[cand(SOL, "kpi_before_after")], pull_lines=[PullLine(section=SOL, text=LINE)]), include_charts=False)
    assert [r.rung for r in result.report.repairs] == ["pull_line"] and result.report.kinds_used == TODAY
    assert any(d.reason == CHARTS_OFF for d in result.report.declined)
    assert not any(o.inserts and o.inserts[0].kind for o in calls)


def test_pass_ignores_kit_unless_ready(tmp_path) -> None:
    for state in ("stale", "failed", "running"):
        render, _ = scripted(tmp_path, spill(7.5), CLEAN)
        result = run(render, kit(pull_lines=[PullLine(section=SOL, text=LINE)]), kit_state=state)
        assert result.report.kit_state == state and result.report.wording == [] and result.report.repairs == []
        assert [page.page for page in result.report.left] == [7]


def test_pass_upwork_safe_masks_kit_text(tmp_path) -> None:
    raw = kit(pull_lines=[PullLine(section=SOL, text="Write to brandon@hoyack.com or www.hoyack.com")])
    masked = docs._upwork_safe_kit(raw, SimpleNamespace(upwork_safe=True), None)
    assert masked.pull_lines == [] and masked.images is raw.images
    assert docs._upwork_safe_kit(raw, SimpleNamespace(upwork_safe=False), None) is raw
    render, _ = scripted(tmp_path, spill(7.5), CLEAN)
    result = run(render, masked)
    assert result.report.wording == []


def test_generate_pdf_resolves_kit_charts_and_masks_text_before_the_pass(standard_bound, fake_render, tmp_path, monkeypatch) -> None:
    s, proposal, _ = standard_bound
    proposal.upwork_safe = True
    s.add(proposal); s.commit()
    k = LayoutKit(draft_hash="checked by Task 10, not here", candidates=[ChartCandidate(section="Pricing", kind="pricing_bar")],
                  pull_lines=[PullLine(section=SOL, text="Mail brandon@hoyack.com")])
    seen = {}
    monkeypatch.setattr(docs, "_layout_kit", lambda session, proposal_id, draft_raw: (k, "ready"))
    monkeypatch.setattr(charts, "resolve_kit", lambda candidates, schedule, *, cache_dir, mask=None:
                        seen.update(candidates=list(candidates), schedule=schedule, cache_dir=cache_dir, mask=mask)
                        or {"images": {"pricing_bar": IMG}, "rows": {"pricing_bar": [{"label": "M1", "share": 100}]}, "omitted": [("timeline", "engine charts print only with an adopted offer")]})
    real_resolve = charts.resolve
    monkeypatch.setattr(charts, "resolve", lambda *a, **kw: seen.update(resolve_mask=kw.get("mask")) or real_resolve(*a, **kw))
    real_pass = docs.run_layout_pass
    monkeypatch.setattr(docs, "run_layout_pass", lambda render, **kw:
                        seen.update(kit=kw["kit"], kit_state=kw["kit_state"], texts=kw["section_texts"], seed=kw["seed"], short_bid=kw["short_bid"], redraw=kw.get("redraw")) or real_pass(render, **kw))

    def blank_pdf(html_path: Path, pdf_path: Path) -> None:
        writer = PdfWriter()
        writer.add_blank_page(612, 792)
        with open(pdf_path, "wb") as handle:
            writer.write(handle)

    monkeypatch.setattr(docs, "_render_html_to_pdf", blank_pdf)
    record = docs.generate_pdf(s, proposal.id, force=True, output_dir=tmp_path / "pdf", persist=False)
    assert [c.kind for c in seen["candidates"]] == ["pricing_bar"] and seen["schedule"] is not None and seen["cache_dir"] is not None
    assert callable(seen["redraw"])
    assert seen["kit"].images == {"pricing_bar": IMG} and seen["kit"].pull_lines == [] and seen["kit_state"] == "ready"
    assert seen["kit"].omitted == {"timeline": "engine charts print only with an adopted offer"} and seen["short_bid"] is False
    assert seen["kit"].candidates[0].rows == [{"label": "M1", "share": 100}]   # the numeric candidate reaches the planner with the rows resolve_kit computed
    with pytest.raises(charts.data.ChartOmitted):
        seen["mask"]("Mail brandon@hoyack.com")
    assert seen["mask"]("Mail the team") == "Mail the team"
    assert seen["resolve_mask"] is not None   # today's six kinds take the same mask through engagement_binding.bind
    assert "<!-- chart:phases -->" in seen["texts"]["Pricing"] and seen["seed"] == variety_seed(proposal.id)
    assert CheckReport.model_validate_json(record.check_report_json).layout.kit_state == "ready"


def test_numeric_candidate_gets_rows_from_resolve_kit_and_places_in_pricing(monkeypatch) -> None:
    """A numeric kind's kit rows are None (Task 8 clears them): the planner must see the rows resolve_kit computed, or choose drops
    every numeric candidate for want of density. Real REGISTRY, a small Pricing hole, a pricing_bar nomination."""
    monkeypatch.setattr(registry, "REGISTRY", REAL_REGISTRY)
    monkeypatch.setattr(repair, "figure_html", lambda candidate, kind, images: images[candidate.kind].svg)
    pricing_hole = build_measure([(OV, 4, 4, 9.6), (ISS, 5, 5, 9.5), (SOL, 6, 6, 9.4), (EXP, 7, 7, 9.2), (SCOPE, 8, 8, 9.0),
                                  (PRICING, 9, 10, 7.3), (EXEC, 11, 11, 9.0)])   # Pricing spills onto page 10 and ends at 0.70: a small hole
    bare = kit(candidates=[cand(PRICING, "pricing_bar")], images={"pricing_bar": IMG})
    _, repairs, declined = plan(pricing_hole, bare)
    assert repairs == [] and Declined(item=f"page 10 ({PRICING})", reason=NO_FIT) in declined   # rows None: the schema sees no parts
    # pricing_bar's fixed STACKED_HEIGHT: (150 + 32) / 902 = 0.202, inside the window of the 0.303-free hole, [0.053, 0.303]
    rows = [{"id": f"M{i}", "label": f"M{i}", "price": 12000, "price_label": "$12,000", "share": share} for i, share in enumerate((34, 33, 33))]
    _, repairs, _ = plan(pricing_hole, kit(candidates=[cand(PRICING, "pricing_bar", rows=rows)], images={"pricing_bar": IMG}))
    assert [(r.rung, r.kind, r.hole.page) for r in repairs] == [("chart", "pricing_bar", 10)]


def test_chart_text_masked_and_rule_checked_at_placement() -> None:
    """Spec §5.6 / A6: every chart's text passes the export text rules at placement; a hit declines the candidate with TEXT_RULE."""
    leaky = SimpleNamespace(title="Kickoff on TBD", caption="", alt="", svg="<svg><text>TBD</text></svg>")
    _, repairs, declined = plan(spill(7.5), kit(candidates=[cand(SOL, "kpi_before_after")], images={"kpi_before_after": leaky}))
    assert repairs == [] and Declined(item=f"candidate kpi_before_after ({SOL})", reason=TEXT_RULE) in declined   # an unfilled placeholder in the title
    table = cand(SOL, "cf", rows=[{"current": "Spreadsheets at $4,000 a month", "future": "One queue"}] * 4, title="Four changes")
    _, repairs, declined = plan(spill(7.5), kit(candidates=[table]))
    assert repairs == [] and Declined(item=f"candidate cf ({SOL})", reason=TEXT_RULE) in declined   # a stray dollar amount outside Pricing, in a cell
    clean = cand(SOL, "cf", rows=[{"current": "Spreadsheets", "future": "One queue"}] * 4, title="Four changes")
    _, repairs, _ = plan(spill(7.5), kit(candidates=[table, clean]))
    assert [(r.rung, r.kind) for r in repairs] == [("chart", "cf")]   # the guard drops the leaky candidate and the clean one still serves the hole


def test_upwork_safe_kit_masks_strings_only() -> None:
    """Ruling P35: None and numbers pass through; a None title, a None owner and a float KPI cell are not handed to the masker."""
    from app.services.layout.kit import FillerSection, RiskRow
    risk = RiskRow(risk="Mail brandon@hoyack.com", likelihood="Low", impact="High", mitigation="Weekly review", owner=None)
    raw = kit(candidates=[cand(SOL, "kpi_before_after", rows=[{"metric": "Hours", "current": 40.5, "target": 12, "unit": "h"}], title=None)],
              fillers=[FillerSection(key="risk_management", heading="How we manage risk", text="text", risks=[risk])])
    masked = docs._upwork_safe_kit(raw, SimpleNamespace(upwork_safe=True), None)
    assert masked.candidates[0].title is None and masked.candidates[0].assumption is None
    assert masked.candidates[0].rows == [{"metric": "Hours", "current": 40.5, "target": 12, "unit": "h"}]
    assert masked.fillers == []


def test_level_3_glance_redraw_is_masked(standard_bound, monkeypatch) -> None:
    """Ruling P36: the glance chart redrawn at the fit height takes the Upwork-safe mask like every other printed chart."""
    from app.services import engagement_binding
    s, proposal, _ = standard_bound
    draft = engagement_binding.bind(s, proposal, docs.latest_proposal_draft(s, proposal.id), charts=False)
    drawn = []
    monkeypatch.setattr(charts.render, "render_chart", lambda spec, cache_dir=None: drawn.append(spec) or IMG)
    given = {"images": {"investment": SimpleNamespace(title="old")}, "omitted": []}
    out = docs._glance_fit_charts(given, draft, 3, mask=lambda text: "M:" + text)
    assert out["images"]["investment"] is IMG and drawn
    assert drawn[0]["title"].startswith("M:") and drawn[0]["alt"].startswith("M:")


def test_a_dropped_chart_is_neither_a_kind_used_nor_counted() -> None:
    """Ruling P37: the text guard runs before the section texts are cut, so the dropped chart's marker line is gone."""
    leaky = SimpleNamespace(title="Kickoff on TBD", caption="", alt="", svg="<svg/>")
    clean = SimpleNamespace(title="Fine", caption="", alt="", svg="<svg><text>$36,000</text></svg>")
    charts_in = {"images": {"investment": leaky, "phases": clean, "hours": clean}, "omitted": []}
    guarded = docs._guard_chart_text(charts_in)
    assert set(guarded["images"]) == {"phases", "hours"} and guarded["omitted"] == [("investment", TEXT_RULE)]
    markdown = ("# Engagement at a Glance\n\n" + TEXTS[docs.GLANCE_HEADING] + "\n\n# Pricing\n\n" + TEXTS[PRICING]
                + "\n\n# Master Services Agreement\n\nx")
    texts = docs._section_texts(markdown, set(guarded["images"]))
    assert "<!-- chart:investment -->" not in texts[docs.GLANCE_HEADING] and "<!-- chart:phases -->" in texts[PRICING]
    state = repair.initial_state(texts)
    assert (state.used_kinds, state.charts_total) == ({"phases", "hours"}, 0)
    assert "Master Services Agreement" not in texts


def test_existing_chart_dropped_when_its_text_fails_the_rules(standard_bound, fake_render, tmp_path, monkeypatch) -> None:
    s, proposal, _ = standard_bound
    inner = charts.render.render_chart
    monkeypatch.setattr(charts.render, "render_chart",
                        lambda spec, cache_dir=None: inner({**spec, "title": "Kickoff on TBD"} if spec["kind"] == "investment" else spec, cache_dir))
    printed = []

    def blank_pdf(html_path: Path, pdf_path: Path) -> None:
        printed.append(html_path.read_text(encoding="utf-8"))
        writer = PdfWriter()
        writer.add_blank_page(612, 792)
        with open(pdf_path, "wb") as handle:
            writer.write(handle)

    monkeypatch.setattr(docs, "_render_html_to_pdf", blank_pdf)
    record = docs.generate_pdf(s, proposal.id, force=True, output_dir=tmp_path / "pdf", persist=False)
    assert "Kickoff on TBD" not in printed[-1] and 'class="chart investment"' not in printed[-1]
    report = CheckReport.model_validate_json(record.check_report_json)
    assert any("Chart investment was left out" in f.message and TEXT_RULE in f.message for f in report.findings)


def test_docx_drops_the_same_chart_the_pdf_drops(standard_bound, fake_render, tmp_path, monkeypatch) -> None:
    """F7: the DOCX runs today's charts through the same export-text-rule guard as the PDF (after masking), so both formats carry
    the same charts (the failing chart's picture is not embedded) and the check report names the dropped one."""
    from docx import Document

    s, proposal, _ = standard_bound

    def pictures(out: str) -> tuple[int, CheckReport]:
        record = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / out, persist=False)
        return len(Document(str(tmp_path / out / record.filename)).inline_shapes), CheckReport.model_validate_json(record.check_report_json)

    clean, _ = pictures("clean")
    inner = charts.render.render_chart
    monkeypatch.setattr(charts.render, "render_chart",
                        lambda spec, cache_dir=None: inner({**spec, "title": "Kickoff on TBD"} if spec["kind"] == "investment" else spec, cache_dir))
    guarded, report = pictures("guarded")
    assert guarded == clean - 1
    assert any("Chart investment was left out" in f.message and TEXT_RULE in f.message for f in report.findings)


def test_chart_smaller_than_its_hole_is_named_in_left(tmp_path) -> None:
    def pages(sol_end: float):
        return build_measure([(OV, 4, 4, 9.6), (ISS, 5, 5, 9.5), (SOL, 6, 7, sol_end), (EXP, 8, 8, 4.51), (SCOPE, 9, 9, 9.0),
                              (PRICING, 10, 10, 9.7), (EXEC, 11, 11, 8.0)])
    # render 1: Solutions ends p7 at 0.718 (free 0.282) and Relevant Experience at 0.40 (free 0.60): two holes, key (2, 0.882).
    # render 2 (the chart placed): p7 at 0.729 (free 0.271), key (2, 0.871): kept. Nothing more is planned.
    render, _ = scripted(tmp_path, pages(7.5), pages(7.6))
    result = run(render, kit(candidates=[cand(SOL, "kpi_before_after")]))
    reasons = {left.page: left.reason for left in result.report.left}
    assert reasons[7] == CHART_SMALL.format(h=0.25, free=0.271)   # the stub kind has no height_px: h is the quarter fraction
    assert [(r.rung, r.page) for r in result.report.repairs] == [("chart", 7)]


def test_real_labelled_register_reports_its_placed_height_and_prints_rows_once(tmp_path, monkeypatch) -> None:
    """F6: the actual labelled rung carries its label-inclusive height into a kept residual hole."""
    from tests.layout.test_repair_kit import REAL_FIGURE_HTML, risk_filler

    monkeypatch.setattr(registry, "REGISTRY", REAL_REGISTRY)
    monkeypatch.setattr(repair, "figure_html", REAL_FIGURE_HTML)
    render, _ = scripted(tmp_path, spill(6.0), spill(6.5))
    result = run(render, kit(fillers=[risk_filler()], images={}))
    assert [r.rung for r in result.report.repairs] == ["labelled_figure"]
    height = (48 + 5 * 22 + registry.CAPTION_PX + repair.PROPOSED_LABEL_PX) / registry.PAGE_BODY_PX
    assert result.report.left[0].reason == CHART_SMALL.format(h=height, free=1 - result.measure.pages[6].fill)
    rendered = docs._parse_markdown(f"# Proposal\n\n# {SOL}\n\nA source paragraph.\n", tmp_path, layout=result.overrides)
    assert rendered.count('class="proposed-label"') == 1
    assert rendered.count("5 risks, each with a mitigation</figcaption>") == 1
    assert all(rendered.count(f"Vendor risk {i}") == 1 for i in range(5))
    assert result.report.wording[0].text.startswith(repair.PROPOSED_LABEL + "\n5 risks, each with a mitigation\n")


def test_redraws_are_not_document_renders(tmp_path, monkeypatch) -> None:
    """§3.9 item 1 / Global Constraints: a chart redraw is not one of the max_renders document renders. Render 1 plans the bar at
    211 px, render 2 resizes it to 420 px, render 3 has no hole, the final render ships: four renders, two redraws."""
    monkeypatch.setitem(REG, "pricing_bar", STRETCH)
    monkeypatch.setattr(repair, "figure_html", REAL_FIGURE_HTML)
    render, calls = scripted(tmp_path, pricing_hole(0.30), pricing_hole(0.53), pricing_hole(0.10))
    drawn: list = []
    result = run(render, kit(candidates=[cand(PRICING, "pricing_bar")], images={"pricing_bar": BAR_IMG}), redraw=drawing(drawn))
    assert result.renders == len(calls) == LIMITS.max_renders == 4
    assert drawn == [("pricing_bar", 211), ("pricing_bar", 420)]
    assert [(r.rung, r.kind) for r in result.report.repairs] == [("chart", "pricing_bar"), ("resize", "pricing_bar")]
    assert result.report.kinds_used == [*TODAY, "pricing_bar"]


def test_kit_redraw_renders_through_the_chart_cache_once_per_size(monkeypatch) -> None:
    """DS owns rendering: the hook draws through charts.redraw_kit into the chart cache, with the export's mask, and asks for a
    (kind, px) pair once per export however often the planner calls it."""
    seen: list = []
    monkeypatch.setattr(charts, "redraw_kit", lambda kind, schedule, *, height, cache_dir=None, mask=None:
                        seen.append((kind, schedule, height, cache_dir, mask)) or IMG)
    schedule, mask = object(), (lambda text: text)
    hook = docs._kit_redraw(schedule, mask)
    assert hook("pricing_bar", 300) is IMG and hook("pricing_bar", 300) is IMG and hook("pricing_bar", 420) is IMG
    cache = charts.render.cache_dir()
    assert seen == [("pricing_bar", schedule, 300, cache, mask), ("pricing_bar", schedule, 420, cache, mask)]


def test_kept_resize_residual_hole_reports_its_latest_height(tmp_path, monkeypatch) -> None:
    """F6: an actual retained resize, with free space remaining, reports the new drawn height."""
    monkeypatch.setitem(REG, "pricing_bar", STRETCH)
    monkeypatch.setattr(repair, "figure_html", REAL_FIGURE_HTML)
    render, calls = scripted(tmp_path, pricing_hole(0.30), pricing_hole(0.29), pricing_hole(0.26))
    drawn = []
    result = run(render, kit(candidates=[cand(PRICING, "pricing_bar")], images={"pricing_bar": BAR_IMG}), redraw=drawing(drawn))
    assert drawn == [("pricing_bar", 211), ("pricing_bar", 420)]
    assert [r.rung for r in result.report.repairs] == ["chart", "resize"]
    height = registry.height_fraction(STRETCH, None, title=BAR_IMG.title, px=420)
    left = next(row for row in result.report.left if row.page == 9)
    assert left.reason == CHART_SMALL.format(h=height, free=0.26)
    assert result.overrides.inserts[0].html == '<svg height="420"/>'
    assert result.renders == len(calls) == 4


def test_markdown_drops_the_same_chart_the_pdf_drops(standard_bound, fake_render, tmp_path, monkeypatch) -> None:
    """OI-LC2: the Markdown export runs today's charts through the export-text-rule guard the PDF and the DOCX run, so the
    failing chart prints no figure line and the check report names it."""
    s, proposal, _ = standard_bound
    inner = charts.render.render_chart
    monkeypatch.setattr(charts.render, "render_chart",
                        lambda spec, cache_dir=None: inner({**spec, "title": "Kickoff on TBD"} if spec["kind"] == "investment" else spec, cache_dir))
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "md", persist=False)
    text = (tmp_path / "md" / record.filename).read_text(encoding="utf-8")
    assert "Kickoff on TBD" not in text and "*Figure: Milestones over time." in text
    assert not re.search(r"\*Figure: (?:\d+% of the fee is invoiced at|\d+ payments; the largest)", text)   # Task 8's investment titles
    report = CheckReport.model_validate_json(record.check_report_json)
    assert any("Chart investment was left out" in f.message and TEXT_RULE in f.message for f in report.findings)


@needs_chromium
def test_filler_render_measures_a_section_end_for_the_filler(standard_bound, fake_render, pdf_dir) -> None:
    """rc.3 §3.13: the unnumbered filler still ends with its own sentinel in a measuring render, so the measure has a SectionEnd
    for its heading and the pass can read its last page."""
    from app.models import Client
    from app.services import engagement_binding
    from app.services.engine_pricing import bind_standard
    from app.services.layout.measure import measure_pdf
    from app.services.layout.overrides import FillerInsert, LayoutOverrides

    s, p, base_dir = standard_bound
    client = s.get(Client, p.client_id)
    draft = engagement_binding.bind(s, p, bind_standard(s, p, docs.latest_proposal_draft(s, p.id), charts=True), charts=True)
    markdown = docs._render_markdown(p, client, [], None, draft, base_dir, visuals=None)
    filler = FillerInsert("Solutions That Define Success", "How we run the engagement",
                          '<p class="proposed-label">Label.</p><p>A weekly call and a written status note.</p>', "A weekly call.")
    layout = LayoutOverrides(sentinels=True, filler=filler)
    html = docs._markdown_text_to_print_html(markdown, base_dir, "t", layout=layout, charts=docs._draft_charts(draft))
    (pdf_dir / "filler.html").write_text(html, encoding="utf-8")
    docs._render_html_to_pdf(pdf_dir / "filler.html", pdf_dir / "filler.pdf")
    measure = measure_pdf(pdf_dir / "filler.pdf", docs._layout_sentinels(markdown, layout))
    headings = [end.heading for end in measure.sections]
    assert "How we run the engagement" in headings
    assert headings.index("Solutions That Define Success") + 1 == headings.index("How we run the engagement")


def test_upwork_safe_kit_drops_a_reformatted_client_address():
    raw = kit(tightened=[TightenedSection(section=SOL, text="Visit 4500 Fredericksburg Rd San Antonio TX 78201 weekly.", must_keep=[])],
              pull_lines=[PullLine(section=SOL, text=LINE)])
    client = SimpleNamespace(address="4500 Fredericksburg Rd, San Antonio, TX 78201")
    safe = docs._upwork_safe_kit(raw, SimpleNamespace(upwork_safe=True), client)
    assert safe.tightened == [] and [p.text for p in safe.pull_lines] == [LINE]
