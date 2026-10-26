"""The HTML-stage layout levers. Rendering only: the stored Markdown never changes."""

import html as html_mod
from pathlib import Path

import app.services.design_tokens as dt
import app.services.document_service as docs
from app.models import Client
from app.services import charts as chart_service
from app.services import engagement_binding
from app.services.engagement import GLANCE_HEADING, OUT_OF_SCOPE_POINTER
from app.services.engine_pricing import bind_standard
from app.services.layout.overrides import LayoutOverrides, prose_html
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401

HEADER = ("LMI Ops", "Lighting Maintenance Inc.")
TMP = Path("/tmp")  # base_dir for synthetic Markdown without images (as test_ws13_print_html does)


def _bound_draft(s, p):
    draft = bind_standard(s, p, docs.latest_proposal_draft(s, p.id), charts=True)
    return engagement_binding.bind(s, p, draft, charts=True)


def _html(s, p, base_dir: Path, **kw) -> str:
    """The print HTML as generate_pdf builds it (charts and visuals included), layout= passed through."""
    client = s.get(Client, p.client_id)
    draft = _bound_draft(s, p)
    visuals = docs._export_visuals(s, p, client, draft)
    markdown = docs._render_markdown(p, client, [], None, draft, base_dir, visuals=visuals)
    return docs._markdown_text_to_print_html(markdown, base_dir, "t", charts=docs._draft_charts(draft), visuals=visuals,
                                             header=HEADER, **kw)


def _section(html: str, heading: str) -> str:
    """One numbered <section> by its heading text, as printed."""
    h1 = html.index(f"</span>{html_mod.escape(heading)}</h1>")
    start = html.rindex("<section", 0, h1)
    return html[start:html.index("</section>", start) + len("</section>")]


def _glance(html: str) -> str:
    glance = html[html.index('<section class="section glance'):]
    return glance[:glance.index("</section>") + len("</section>")]


def test_compact_override_wins_over_estimate() -> None:
    long_issues = "y" * 4000  # over PAGE_UNIT_CAPACITY: the estimate packs nothing after it
    md = f"# T\n\n# Overview & Objectives\n\nshort\n\n# Issues You Face\n\n{long_issues}\n\n# Pricing\n\nshort\n"
    assert " compact" not in docs._markdown_text_to_print_html(md, TMP, "t")
    forced = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(compact_headings={"Issues You Face", "Pricing"}))
    assert '<section class="section issues compact density-body">' in forced
    assert '<section class="section pricing compact density-body">' in forced
    short = md.replace(long_issues, "short")  # the estimate packs Issues and Pricing here
    assert '<section class="section issues compact density-body">' in docs._markdown_text_to_print_html(short, TMP, "t")
    assert " compact" not in docs._markdown_text_to_print_html(short, TMP, "t", layout=LayoutOverrides(compact_headings=set()))
    # None means the renderer's own estimate; a default LayoutOverrides changes nothing.
    assert docs._markdown_text_to_print_html(short, TMP, "t", layout=LayoutOverrides()) == docs._markdown_text_to_print_html(short, TMP, "t")


def _parsed(text: str) -> str:
    """The parser's markup for text as the whole body of the Overview section, heading and section close left off."""
    rendered = _section(docs._parse_markdown(f"# T\n\n# Overview & Objectives\n\n{text}\n", TMP), "Overview & Objectives")
    return rendered[rendered.index("</h1>\n") + len("</h1>\n"):rendered.rindex("\n</section>")]


def test_prose_html_matches_the_parser_markup() -> None:
    text = "Para one **bold** here.\n\n- first\n- second\n\n1. step\n\nPara <two> & last."
    body = _parsed(text)
    # The keep-with-next wrapper closes after the first block ("<p>Para one…</p>\n</div>"): prose_html emits the parser's
    # block markup without the wrapper, so both assertions compare against the body with that one close stripped.
    unwrapped = body.replace("\n</div>", "", 1)
    assert "\n</div>" in body and prose_html(text) == unwrapped
    assert "<p>Para one <strong>bold</strong> here.</p>\n<ul>\n<li>first</li>\n<li>second</li>\n</ul>\n<ol>\n<li>step</li>\n</ol>" in unwrapped
    assert prose_html("") == "" and prose_html("x") == "<p>x</p>"
    # List lines are told apart line by line, as the parser does: a list that follows a text line with no blank line
    # between them is a list, not a run-on paragraph.
    lead_in = "We will:\n- a\n- b"
    assert prose_html(lead_in) == "<p>We will:</p>\n<ul>\n<li>a</li>\n<li>b</li>\n</ul>" == _parsed(lead_in).replace("\n</div>", "", 1)
    assert prose_html("* x\n* y\n\n2. next") == "<ul>\n<li>x</li>\n<li>y</li>\n</ul>\n<ol>\n<li>next</li>\n</ol>"
    assert prose_html("**Bold** is not a bullet.\nSecond line.") == "<p><strong>Bold</strong> is not a bullet. Second line.</p>"


def _with_many_exclusions(monkeypatch) -> None:
    """Seven exclusions: the glance ladder prints them cut, with its own pointer line (engagement._out_of_scope)."""
    real = docs.latest_proposal_draft

    def latest(session, proposal_id):
        draft = real(session, proposal_id)
        return draft.model_copy(update={"scope_limitations": [f"Item {i} is excluded." for i in range(7)]})

    monkeypatch.setattr(docs, "latest_proposal_draft", latest)


def test_glance_fit_level_1_uses_pointer_and_drops_bullets(standard_bound, fake_render, monkeypatch) -> None:
    s, p, tmp_path = standard_bound
    plain = _html(s, p, tmp_path)
    assert "<p><strong>Out of scope</strong></p>\n<ul>\n<li>Hosting is excluded.</li>\n</ul>" in _glance(plain)
    assert OUT_OF_SCOPE_POINTER not in _glance(plain)
    html = _html(s, p, tmp_path, layout=LayoutOverrides(glance_fit_level=1))
    glance = _glance(html)
    assert "<p><strong>Out of scope</strong></p>\n<p>See Scope Limitations (Phase 1).</p>" in glance
    assert "<li>Hosting is excluded.</li>" not in glance and glance.count(OUT_OF_SCOPE_POINTER) == 1
    assert glance.count("<li>") == _glance(plain).count("<li>") - 1  # only the out-of-scope bullet goes; assumptions stay
    assert "<li>Hosting is excluded.</li>" in _section(html, "Scope Limitations (Phase 1)")  # printed in full there
    assert html.replace(glance, "") == plain.replace(_glance(plain), "")  # nothing outside the glance changes
    # The ladder's own pointer line is not doubled.
    _with_many_exclusions(monkeypatch)
    pointed = _glance(_html(s, p, tmp_path, layout=LayoutOverrides(glance_fit_level=1)))
    assert pointed.count(OUT_OF_SCOPE_POINTER) == 1 and "is excluded.</li>" not in pointed


def test_glance_fit_level_1_skipped_when_scope_hidden(standard_bound, fake_render) -> None:
    s, p, tmp_path = standard_bound
    p.hide_scope_limitations = True
    s.add(p); s.commit(); s.refresh(p)
    plain = _html(s, p, tmp_path)
    assert "Out of scope" not in _glance(plain) and "Scope Limitations (Phase 1)</h1>" not in plain
    level1 = _html(s, p, tmp_path, layout=LayoutOverrides(glance_fit_level=1))
    assert level1 == plain and OUT_OF_SCOPE_POINTER not in level1
    # Bullets without a Scope section in the document (the pointer would point nowhere): dropped, no pointer printed.
    md = f"# T\n\n# {GLANCE_HEADING}\n\n**Out of scope**\n\n- Hosting is excluded.\n\n# Pricing\n\np\n"
    html = docs._parse_markdown(md, TMP, layout=LayoutOverrides(glance_fit_level=1))
    assert "<li>Hosting is excluded.</li>" not in html and OUT_OF_SCOPE_POINTER not in html
    assert "<p><strong>Out of scope</strong></p>" in html


def test_glance_fit_level_2_adds_the_compact_class(standard_bound, fake_render) -> None:
    s, p, tmp_path = standard_bound
    html = _html(s, p, tmp_path, layout=LayoutOverrides(glance_fit_level=2))
    assert '<section class="section glance glance-compact density-dense">' in html
    assert ".section.glance.glance-compact table {" in html and ".section.glance.glance-compact li {" in html
    assert OUT_OF_SCOPE_POINTER in _glance(html)  # the levels are cumulative
    # The compact rules are in every print CSS, so the class is looked for on the section tag.
    assert 'class="section glance glance-compact' not in _html(s, p, tmp_path, layout=LayoutOverrides(glance_fit_level=1))


def test_glance_fit_level_3_redraws_investment_at_the_fit_height(standard_bound, fake_render, monkeypatch) -> None:
    s, p, _ = standard_bound
    draft = _bound_draft(s, p)
    charts = docs._draft_charts(draft)
    assert set(charts["images"]) == {"investment", "phases", "hours"}
    specs: list[dict] = []
    faked = chart_service.render.render_chart  # the fake_render fixture's fake

    def spy(spec, cache_dir=None):
        specs.append(spec)
        return faked(spec, cache_dir)

    monkeypatch.setattr(chart_service.render, "render_chart", spy)
    assert docs._glance_fit_charts(charts, draft, 2) is charts and specs == []
    fit = docs._glance_fit_charts(charts, draft, 3)
    assert [(spec["kind"], spec["height"]) for spec in specs] == [("investment", dt.GLANCE_CHART_FIT_HEIGHT_PX)]
    assert dt.GLANCE_CHART_FIT_HEIGHT_PX == 140 < dt.GLANCE_CHART_HEIGHT_PX
    assert fit["images"]["investment"] is not charts["images"]["investment"]
    assert fit["images"]["phases"] is charts["images"]["phases"] and fit["omitted"] == charts["omitted"]
    assert docs._glance_fit_charts(None, draft, 3) is None
    assert docs._glance_fit_charts({"images": {}, "omitted": []}, draft, 3) == {"images": {}, "omitted": []}


def test_glance_fit_level_3_answers_none_when_the_redraw_fails(standard_bound, fake_render, monkeypatch) -> None:
    """A redraw the renderer refuses (or that fails any other way) never fails the export: the caller gets None, keeps the
    chart it has, and the layout pass reports the page left."""
    s, p, _ = standard_bound
    draft = _bound_draft(s, p)
    charts = docs._draft_charts(draft)

    def refuse(spec, cache_dir=None):
        raise chart_service.data.ChartOmitted("the chart did not draw")

    def crash(spec, cache_dir=None):
        raise RuntimeError("renderer crashed")

    for failing in (refuse, crash):
        monkeypatch.setattr(chart_service.render, "render_chart", failing)
        assert docs._glance_fit_charts(charts, draft, 3) is None
        assert docs._glance_fit_charts(charts, draft, 2) is charts  # below level 3 nothing is drawn, so nothing can fail
    unscheduled = draft.model_copy(update={"engagement": {**draft.engagement, "schedule": None}})
    assert docs._glance_fit_charts(charts, unscheduled, 3) is charts  # no schedule to draw from: the chart stays
