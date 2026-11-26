"""The HTML-stage layout levers. Rendering only: the stored Markdown never changes."""

import html as html_mod
import re
from dataclasses import replace
from pathlib import Path

import app.services.design_tokens as dt
import app.services.document_service as docs
from app.models import Client
from app.services import charts as chart_service
from app.services import engagement_binding
from app.services.engagement import GLANCE_HEADING, OUT_OF_SCOPE_POINTER
from app.services.engine_pricing import bind_standard
from app.services.export_check import extract
from app.services.layout.measure import sentinel_html
from app.services.layout.overrides import FillerInsert, LayoutOverrides, SectionInsert, SectionReplace, prose_html
from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE as EXECUTIVE_SIGNATURE_BLOCK
from tests.layout.test_measure import SENTINEL_LINE, sentinel_slugs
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
    h1 = html.index(f"</span> {html_mod.escape(heading)}</h1>")
    start = html.rindex("<section", 0, h1)
    return html[start:html.index("</section>", start) + len("</section>")]


def _glance(html: str) -> str:
    glance = html[html.index('<section class="section glance'):]
    return glance[:glance.index("</section>") + len("</section>")]


def _figures(html: str) -> list[str]:
    return re.findall(r'<span class="fig-num">Figure (\d+\.\d+)</span>', html)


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


def test_prose_html_prints_inline_markup_as_the_parser_does() -> None:
    """Kit prose carries what drafts carry: a backslash escape prints as its character, a Markdown link is a link, a trailing
    double space is a line break. prose_html reuses the parser's own inline transform, so the two cannot drift apart."""
    text = ("Keep snake\\_case and C\\# as written, see [the site](https://x.test/a_b).\n\n"
            "- an item with [a link](https://y.test) and **bold** snake\\_case\n\n"
            "Line one.  \nLine two.")
    html = prose_html(text)
    assert html == _parsed(text).replace("\n</div>", "", 1)
    assert "snake_case" in html and "C#" in html and "\\" not in html
    assert '<a href="https://x.test/a_b">the site</a>' in html and '<a href="https://y.test">a link</a>' in html
    assert "<strong>bold</strong>" in html and "Line one.<br> Line two." in html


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
    assert set(charts["images"]) == {"investment", "phases"}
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


def test_glance_fit_level_3_keeps_the_charts_when_the_redraw_fails(standard_bound, fake_render, monkeypatch) -> None:
    """A redraw the renderer refuses (or that fails any other way) never fails the export and never costs a chart: the caller
    gets the charts it passed, so the level-3 render equals the level-2 render and the layout pass reports the page left.
    Only a call without charts answers None."""
    s, p, _ = standard_bound
    draft = _bound_draft(s, p)
    charts = docs._draft_charts(draft)

    def refuse(spec, cache_dir=None):
        raise chart_service.data.ChartOmitted("the chart did not draw")

    def crash(spec, cache_dir=None):
        raise RuntimeError("renderer crashed")

    for failing in (refuse, crash):
        monkeypatch.setattr(chart_service.render, "render_chart", failing)
        assert docs._glance_fit_charts(charts, draft, 3) is charts
        assert docs._glance_fit_charts(charts, draft, 2) is charts  # below level 3 nothing is drawn, so nothing can fail
        assert docs._glance_fit_charts(None, draft, 3) is None
    unscheduled = draft.model_copy(update={"engagement": {**draft.engagement, "schedule": None}})
    assert docs._glance_fit_charts(charts, unscheduled, 3) is charts  # no schedule to draw from: the chart stays


def test_insert_appended_after_section_content_and_numbered(standard_bound, fake_render) -> None:
    s, p, tmp_path = standard_bound
    table = "<table><tbody><tr><td>Unbilled work</td><td>One customer record</td></tr></tbody></table>"
    layout = LayoutOverrides(inserts=[
        SectionInsert(heading="Issues You Face", html=table, wording="Three issues, one record", kind="current_future"),
        SectionInsert(heading="Pricing", html='<svg class="pricing_bar"><title>Share by phase</title></svg>',
                      wording="Build is 58% of the total", kind="pricing_bar"),
        SectionInsert(heading="Overview & Objectives", html='<div class="pull-line">Build once, run everywhere.</div>',
                      wording="Build once, run everywhere.", kind=None),
    ])
    html = _html(s, p, tmp_path, layout=layout)
    # "i" and "o" are each section's one paragraph, so the keep-with-next wrapper closes right after them (the "\n</div>\n").
    assert re.search(r'<p[^>]*>i</p>\n</div>\n<figure class="chart table-figure">' + re.escape(table)
                     + r'<figcaption class="numbered"><span class="fig-num">Figure 3\.1</span> — Three issues, one record</figcaption>'
                     r'</figure>\n</section>$', _section(html, "Issues You Face"))
    assert _section(html, "Pricing").endswith(
        '<figure class="chart"><svg class="pricing_bar"><title>Share by phase</title></svg><figcaption class="numbered">'
        '<span class="fig-num">Figure 6.2</span> — Build is 58% of the total</figcaption></figure>\n</section>')
    assert re.search(r'<p[^>]*>o</p>\n</div>\n<div class="pull-line">Build once, run everywhere\.</div>\n</section>$', _section(html, "Overview & Objectives"))
    assert _figures(html) == ["1.1", "3.1", "6.1", "6.2"]  # a pull line takes no number
    text = extract.from_print_html(html)
    assert any("Build once, run everywhere." in sec.text for sec in text.sections)  # a pull line is checked text
    assert not any("Unbilled work" in sec.text or "58%" in sec.text for sec in text.sections)  # figure text is hidden, as charts today
    assert ".pull-line {" in html and "figure.chart.table-figure" in html
    assert _html(s, p, tmp_path, layout=LayoutOverrides(inserts=[SectionInsert("Appendices", table, "t", "x")])) == _html(s, p, tmp_path)  # absent section: ignored


def test_insert_in_the_glance_lands_above_the_kept_tail(standard_bound, fake_render) -> None:
    """The glance's tail (Assumptions and Out of scope) is a kept block that ends the section: what the layout pass adds to
    the glance goes at the end of its content, after the investment chart and above the tail, outside the unbreakable
    unit, and the wrappers stay balanced."""
    s, p, tmp_path = standard_bound
    plain = _glance(_html(s, p, tmp_path))
    insert = SectionInsert(GLANCE_HEADING, "<table></table>", "Cadence", "cadence")
    glance = _glance(_html(s, p, tmp_path, layout=LayoutOverrides(inserts=[insert])))
    added = ('<figure class="chart table-figure"><table></table><figcaption class="numbered">'
             '<span class="fig-num">Figure 1.2</span> — Cadence</figcaption></figure>')
    tail = plain[plain.index('<div class="keep-together">'):]
    assert glance == plain.replace(tail, f"{added}\n{tail}")  # nothing but the insert is added, just above the tail
    assert glance.index("Figure 1.1") < glance.index("Figure 1.2") < glance.index('<div class="keep-together">')
    assert glance.count("<div") == glance.count("</div>")


def test_inserts_land_above_the_executive_summary_signature_block() -> None:
    """An insert goes at the end of the section's content: after its last prose paragraph and above the trailing template
    blocks (the signature block, the rule that closes the section), never below the signatures. A figure and a pull line
    keep the order they were given."""
    md = (f"# T\n\n# Executive Summary\n\nFirst.\n\nLast prose paragraph.\n\n{EXECUTIVE_SIGNATURE_BLOCK}\n\n---\n\n"
          "# Master Services Agreement\n\nTerms.\n")
    plain = docs._markdown_text_to_print_html(md, TMP, "t")
    layout = LayoutOverrides(inserts=[SectionInsert("Executive Summary", "<table></table>", "Commitments", "commitments"),
                                      SectionInsert("Executive Summary", '<div class="pull-line">Close it out.</div>', "Close it out.", None)])
    html = docs._markdown_text_to_print_html(md, TMP, "t", layout=layout)
    figure = ('<figure class="chart table-figure"><table></table><figcaption class="numbered">'
              '<span class="fig-num">Figure 1.1</span> — Commitments</figcaption></figure>')
    assert _section(html, "Executive Summary").endswith(
        f'<p>Last prose paragraph.</p>\n{figure}\n<div class="pull-line">Close it out.</div>\n{_signature(plain)}\n<hr>\n</section>')
    body, plain_body = (page[page.index("<body>"):] for page in (html, plain))  # the figure also brings its CSS into the head
    assert body.replace(_section(html, "Executive Summary"), "") == plain_body.replace(_section(plain, "Executive Summary"), "")


def test_inserts_land_above_the_closing_rule(standard_bound, fake_render) -> None:
    """The export's Executive Summary here has no signature block, only the rule the Markdown closes it with: the insert
    goes above that rule."""
    s, p, tmp_path = standard_bound
    html = _html(s, p, tmp_path, layout=LayoutOverrides(inserts=[SectionInsert("Executive Summary", "<svg></svg>", "Timeline", "timeline")]))
    assert _section(html, "Executive Summary").endswith(
        '<p>e</p>\n</div>\n<figure class="chart"><svg></svg><figcaption class="numbered"><span class="fig-num">Figure 7.1</span>'
        ' — Timeline</figcaption></figure>\n<hr>\n</section>')


def test_a_rule_inside_the_prose_is_not_a_trailing_block() -> None:
    """Only the template blocks that end a section hold the insert back: a rule with prose after it does not."""
    md = "# T\n\n# Overview & Objectives\n\nBefore.\n\n---\n\nAfter.\n"
    html = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(
        inserts=[SectionInsert("Overview & Objectives", "<svg></svg>", "Cap", "k")]))
    overview = _section(html, "Overview & Objectives")
    assert overview.index("<hr>") < overview.index("<p>After.</p>") < overview.index("<figure") and overview.endswith("</figure>\n</section>")


def test_figure_inserts_bring_the_chart_css_when_no_chart_was_drawn() -> None:
    """The chart CSS blocks (break rules, caption type) are part of a print only when it carries a chart; a figure the
    layout pass inserts is a chart figure too, a pull line is not."""
    md = "# T\n\n# Pricing\n\nIntro.\n"
    assert dt.CHART_FIGURE_CSS not in docs._markdown_text_to_print_html(md, TMP, "t")
    figure = LayoutOverrides(inserts=[SectionInsert("Pricing", "<svg></svg>", "Cap", "k")])
    html = docs._markdown_text_to_print_html(md, TMP, "t", layout=figure)
    assert dt.CHART_FIGURE_CSS in html and dt.TOKEN_CHART_CSS in html
    pull = LayoutOverrides(inserts=[SectionInsert("Pricing", '<div class="pull-line">x</div>', "x", None)])
    assert dt.CHART_FIGURE_CSS not in docs._markdown_text_to_print_html(md, TMP, "t", layout=pull)


def test_replace_swaps_body_keeps_heading(standard_bound, fake_render) -> None:
    s, p, tmp_path = standard_bound
    layout = LayoutOverrides(replaces=[
        SectionReplace(heading="Overview & Objectives", html=prose_html("Shorter overview."), wording="Shorter overview."),
        SectionReplace(heading="Pricing", html="<p>Pricing, tightened.</p>", wording="Pricing, tightened.")])
    html = _html(s, p, tmp_path, layout=layout)
    # The replacement html is the section's first block: it sits inside the keep-with-next wrapper, which closes after it.
    assert re.fullmatch(r'<section class="section density-body">\n<div class="keep-with-next">\n<h1[^>]*><span class="num">2</span> Overview &amp; Objectives</h1>\n'
                        r"<p>Shorter overview\.</p>\n</div>\n</section>", _section(html, "Overview & Objectives"))
    pricing = _section(html, "Pricing")
    assert "<p>Pricing, tightened.</p>" in pricing and "<table" not in pricing
    assert pricing.count('<figure class="chart">') == 1  # marker lines survive a swap: the figure stays
    assert _figures(html) == ["1.1", "6.1"]
    assert _section(html, "Issues You Face") == _section(_html(s, p, tmp_path), "Issues You Face")
    assert "<p>o</p>" not in html


def test_split_first_block() -> None:
    """The one split a replacement and a filler share: a leading paragraph, or a leading list through its closing tag, then the
    rest without the newline between the blocks; anything else is a single block."""
    split = docs._split_first_block
    assert split("<p>a</p>") == ("<p>a</p>", "") and split("") == ("", "")
    assert split("\n<p>a</p>\n<p>b</p>") == ("<p>a</p>", "<p>b</p>")
    assert split('<p class="x">a <b>b</b></p><p>c</p>') == ('<p class="x">a <b>b</b></p>', "<p>c</p>")
    assert split("<ul>\n<li>a</li>\n</ul>\n<ol>\n<li>b</li>\n</ol>") == ("<ul>\n<li>a</li>\n</ul>", "<ol>\n<li>b</li>\n</ol>")
    assert split("<ol><li>a</li></ol><p>b</p>") == ("<ol><li>a</li></ol>", "<p>b</p>")
    for whole in ("<pre>a</pre>\n<p>b</p>", "<table></table>\n<p>b</p>", "text first<p>b</p>", "<p>no close"):
        assert split(whole) == (whole, "")


def test_replace_closes_the_keep_unit_after_its_first_block() -> None:
    """The heading and the replacement's first block (a paragraph, or a whole list) are one keep-with-next unit, as for any
    section (§5.2); the rest of a multi-block replacement flows after the unit, so a tightened section that starts mid-page is
    not carried whole to the next page. Replacing a section's prose with prose_html(text) prints what the section prints
    with text as its body."""
    md = "# T\n\n# Overview & Objectives\n\nOld text.\n"
    head = ('<section class="section density-body">\n<div class="keep-with-next">\n'
            '<h1><span class="num">1</span> Overview &amp; Objectives</h1>\n')
    expected = {"a\n\nb\n\n- c": "<p>a</p>\n</div>\n<p>b</p>\n<ul>\n<li>c</li>\n</ul>",
                "- a\n- b\n\nc": "<ul>\n<li>a</li>\n<li>b</li>\n</ul>\n</div>\n<p>c</p>",
                "1. a\n2. b": "<ol>\n<li>a</li>\n<li>b</li>\n</ol>\n</div>",
                "only one": "<p>only one</p>\n</div>"}
    for text, printed in expected.items():
        html = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(
            replaces=[SectionReplace("Overview & Objectives", prose_html(text), text)]))
        assert _section(html, "Overview & Objectives") == head + printed + "\n</section>"
        as_body = docs._markdown_text_to_print_html(f"# T\n\n# Overview & Objectives\n\n{text}\n", TMP, "t")
        assert _section(html, "Overview & Objectives") == _section(as_body, "Overview & Objectives")


def test_a_greeting_line_shares_the_headings_unit_with_the_block_after_it() -> None:
    """The Executive Summary opens with the recipient's name on a line of its own (owner 2026-11-17). That line is not the
    block that completes the heading's keep-with-next unit: the letter's first paragraph joins it, so a page never ends on
    the heading and a bare "James,". The same holds when the layout pass replaces the prose."""
    md = "# T\n\n# Executive Summary\n\nJames,\n\nBody one.\n\nBody two.\n"
    head = ('<section class="section density-body">\n<div class="keep-with-next">\n'
            '<h1><span class="num">1</span> Executive Summary</h1>\n')
    as_body = docs._markdown_text_to_print_html(md, TMP, "t")
    assert _section(as_body, "Executive Summary") == head + "<p>James,</p>\n<p>Body one.</p>\n</div>\n<p>Body two.</p>\n</section>"
    text = "James,\n\nShorter one.\n\nShorter two."
    replaced = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(
        replaces=[SectionReplace("Executive Summary", prose_html(text), text)]))
    assert _section(replaced, "Executive Summary") == head + "<p>James,</p>\n<p>Shorter one.</p>\n</div>\n<p>Shorter two.</p>\n</section>"
    # A greeting with nothing after it still closes its unit, and an ordinary short first paragraph is a block as before.
    alone = docs._markdown_text_to_print_html("# T\n\n# Executive Summary\n\nJames,\n", TMP, "t")
    assert _section(alone, "Executive Summary") == head + "<p>James,</p>\n</div>\n</section>"
    plain = docs._markdown_text_to_print_html("# T\n\n# Executive Summary\n\nShort line.\n\nBody.\n", TMP, "t")
    assert _section(plain, "Executive Summary") == head + "<p>Short line.</p>\n</div>\n<p>Body.</p>\n</section>"


def test_replaced_executive_summary_orders_prose_insert_and_signature() -> None:
    """A multi-block replacement, an insert and the signature block together: the unit, the rest of the prose, the insert, then
    the signature block and the closing rule."""
    md = f"# T\n\n# Executive Summary\n\nOld.\n\n{EXECUTIVE_SIGNATURE_BLOCK}\n\n---\n\n# Master Services Agreement\n\nTerms.\n"
    plain = docs._markdown_text_to_print_html(md, TMP, "t")
    html = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(
        replaces=[SectionReplace("Executive Summary", prose_html("a\n\nb"), "a b")],
        inserts=[SectionInsert("Executive Summary", "<svg></svg>", "Cap", "k")]))
    assert _section(html, "Executive Summary") == (
        '<section class="section density-body">\n<div class="keep-with-next">\n<h1><span class="num">1</span> Executive Summary</h1>\n'
        f'<p>a</p>\n</div>\n<p>b</p>\n<figure class="chart"><svg></svg><figcaption class="numbered"><span class="fig-num">Figure 1.1</span>'
        f' — Cap</figcaption></figure>\n{_signature(plain)}\n<hr>\n</section>')


def test_replace_drops_sub_headings_and_the_whole_body_up_to_the_next_section() -> None:
    md = ("# T\n\n# Overview & Objectives\n\nOld text.\n\n## A sub-heading\n\n- an item\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n\n"
          "# An authored heading\n\nMore old text.\n\n## Approval\n\nOld approval text.\n\n# Issues You Face\n\nKept.\n")
    html = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(
        replaces=[SectionReplace("Overview & Objectives", "<p>New text.</p>", "New text.")]))
    overview = _section(html, "Overview & Objectives")
    assert "<p>New text.</p>" in overview
    # "Approval" is a kept block only inside the contract: in a draft's section it is replaced prose like the rest.
    for gone in ("Old text.", "A sub-heading", "an item", "<table", "An authored heading", "More old text.", "Approval", "Old approval text."):
        assert gone not in overview
    assert "<p>Kept.</p>" in _section(html, "Issues You Face") and overview.count("<div") == overview.count("</div>")


def _signature(html: str) -> str:
    """The signature block as printed: from its opening div through the Calendly line and the div that closes it (a blank
    line inside it prints a spacer div of its own)."""
    start = html.index('<div class="signature-block keep-together">')
    return html[start:html.index("</div>", html.index("https://calendly.com/hoyack", start)) + len("</div>")]


def test_replace_keeps_the_signature_block_after_the_new_prose() -> None:
    """SectionReplace swaps the prose and keeps what the template put in the section: the Executive Summary's signature block
    prints verbatim, once, after the replacement, and nothing outside the section moves."""
    md = (f"# T\n\n# Executive Summary\n\nOld summary.\n\nA second old paragraph.\n\n{EXECUTIVE_SIGNATURE_BLOCK}\n\n"
          "# Master Services Agreement\n\nTerms.\n")
    plain = docs._markdown_text_to_print_html(md, TMP, "t")
    html = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(
        replaces=[SectionReplace("Executive Summary", "<p>New summary.</p>", "New summary.")]))
    signature = _signature(plain)
    assert "-Brandon Cross" in signature and "(512) 967-3270 - Office" in signature and "https://calendly.com/hoyack" in signature
    assert _section(html, "Executive Summary") == (
        '<section class="section density-body">\n<div class="keep-with-next">\n<h1><span class="num">1</span> Executive Summary</h1>\n'
        f"<p>New summary.</p>\n</div>\n{signature}\n</section>")
    assert html.count('<div class="signature-block keep-together">') == 1
    assert html.replace(_section(html, "Executive Summary"), "") == plain.replace(_section(plain, "Executive Summary"), "")


def test_replacing_the_executive_summary_of_an_export_keeps_its_signature(standard_bound, fake_render, monkeypatch) -> None:
    """The same through the export's own Markdown: the section differs from the unreplaced one by the swapped paragraph alone."""
    s, p, tmp_path = standard_bound
    real = docs.latest_proposal_draft

    def latest(session, proposal_id):
        return real(session, proposal_id).model_copy(update={"executive_summary": f"e\n\n{EXECUTIVE_SIGNATURE_BLOCK}"})

    monkeypatch.setattr(docs, "latest_proposal_draft", latest)
    plain = _html(s, p, tmp_path)
    html = _html(s, p, tmp_path, layout=LayoutOverrides(replaces=[SectionReplace("Executive Summary", "<p>Short.</p>", "Short.")]))
    assert _signature(plain) in _section(plain, "Executive Summary")
    assert _section(html, "Executive Summary") == _section(plain, "Executive Summary").replace("<p>e</p>", "<p>Short.</p>")


def test_replace_keeps_the_glance_tail_and_the_chart_in_their_order(standard_bound, fake_render) -> None:
    """A kept block runs to the end of its section: the glance's tail (Assumptions and Out of scope) stays whole after the
    replacement, behind the investment chart whose marker came before it."""
    s, p, tmp_path = standard_bound
    plain = _glance(_html(s, p, tmp_path))
    glance = _glance(_html(s, p, tmp_path, layout=LayoutOverrides(replaces=[SectionReplace(GLANCE_HEADING, "<p>Short glance.</p>", "Short glance.")])))
    tail = plain[plain.index('<div class="keep-together">'):]
    figure = plain[plain.index('<figure class="chart">'):plain.index("</figure>") + len("</figure>")]
    assert glance.endswith(f"{figure}\n{tail}") and glance.count('<div class="keep-together">') == 1
    assert "<p>Short glance.</p>" in glance and "<table" not in glance and "Payment terms" not in glance


def test_replace_keeps_the_contract_blocks() -> None:
    """In the contract the Signatures and Approval blocks are kept blocks too: the replaced terms go, those blocks stay."""
    md = ("# T\n\n# Master Services Agreement\n\nTerms.\n\n## 1. Scope\n\nMore terms.\n\n# Signatures\n\nIN WITNESS WHEREOF.\n\n## Client\n\n"
          "By: ____\n\nDate: ____\n\n# Exhibit A Statement of Work\n\nProject: X\n\n## Approval\n\nClient signature: ____ Date: ____\n")
    plain = docs._markdown_text_to_print_html(md, TMP, "t")
    html = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(
        replaces=[SectionReplace("Master Services Agreement", "<p>Short terms.</p>", "Short terms.")]))
    kept = plain[plain.index('<div class="keep-together">\n<h1>Signatures</h1>'):]
    assert html.endswith(kept) and "<p>Short terms.</p>" in html
    assert "Terms.</p>" not in html.replace("Short terms.</p>", "") and "More terms." not in html and html.count("<div") == html.count("</div>")


def test_filler_is_an_unnumbered_sub_section_without_page_break(standard_bound, fake_render) -> None:
    """rc.3 §3.13: the filler prints as an unnumbered <h2> sub-section of the section it follows: no TOC row, no number,
    its figure numbered on in that section, and every later section keeps the number the DOCX gives it."""
    s, p, tmp_path = standard_bound
    label = "Hoyack's proposed approach for this engagement; confirmed at kickoff"
    filler = FillerInsert(after_heading="Solutions That Define Success", heading="How we run the engagement",
                          html=f'<p class="proposed-label">{label}</p>{prose_html("A weekly call and a written status note.")}',
                          wording="A weekly call and a written status note.")
    cadence = SectionInsert(heading="How we run the engagement", html="<table><tbody><tr><td>Weekly</td></tr></tbody></table>",
                            wording="Cadence", kind="cadence")
    html = _html(s, p, tmp_path, layout=LayoutOverrides(filler=filler, inserts=[cadence]))
    # The filler heading and its label line (the first paragraph of filler.html) are one keep-with-next unit, like every other heading (§5.2).
    assert re.search(r'</section>\n<section class="section filler compact density-body">\n<div class="keep-with-next">\n'
                     r'<h2>How we run the engagement</h2>\n<p class="proposed-label">' + re.escape(label) + r'</p>\n</div>\n<p>A weekly call', html)
    assert html.index("Solutions That Define Success</h1>") < html.index("<h2>How we run the engagement</h2>") < html.index("Scope Limitations (Phase 1)</h1>")
    assert "How we run the engagement</td>" not in html and "How we run the engagement</h1>" not in html  # no TOC row, no number
    assert "<td>5  Scope Limitations (Phase 1)</td>" in html and "<td>6  Pricing</td>" in html and "<td>7  Executive Summary</td>" in html
    assert _figures(html) == ["1.1", "4.1", "6.1"]  # the filler's figure numbers on in Solutions (4); Pricing keeps 6
    assert ".proposed-label {" in html
    assert ".section.filler {" not in html  # no rule of its own: `.section.compact` (the component CSS) removes the page break
    # An anchor the document does not have: the filler is ignored, nothing else changes.
    assert _html(s, p, tmp_path, layout=LayoutOverrides(filler=replace(filler, after_heading="Appendices"))) == _html(s, p, tmp_path)


def _filler_section(filler_html: str, *inserts: SectionInsert) -> str:
    """The filler section of a small synthetic document, printed with filler_html (and inserts on its heading)."""
    md = "# T\n\n# Solutions That Define Success\n\ntext\n\n# Pricing\n\np\n"
    filler = FillerInsert("Solutions That Define Success", "Phase gates", filler_html, "x")
    html = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(filler=filler, inserts=list(inserts)))
    start = html.index('<section class="section filler')
    return html[start:html.index("</section>", start) + len("</section>")]


FILLER_HEAD = ('<section class="section filler compact density-body">\n<div class="keep-with-next">\n'
               '<h2>Phase gates</h2>\n')


def test_filler_html_splits_after_its_first_block() -> None:
    """The filler's heading pairs with the first block of its html: a paragraph, or a whole list (§5.2). The rest flows after
    the unit; html that starts with anything else is the heading's one unit. Its own figure follows the unit either way."""
    assert _filler_section("<ul>\n<li>a</li>\n</ul>\n<p>b</p>") == FILLER_HEAD + "<ul>\n<li>a</li>\n</ul>\n</div>\n<p>b</p>\n</section>"
    assert _filler_section(f'<p class="proposed-label">L</p>\n{prose_html("x" + chr(10) * 2 + "y")}') == (
        FILLER_HEAD + '<p class="proposed-label">L</p>\n</div>\n<p>x</p>\n<p>y</p>\n</section>')
    assert _filler_section("<table></table>\n<p>b</p>") == FILLER_HEAD + "<table></table>\n<p>b</p>\n</div>\n</section>"
    table = SectionInsert("Phase gates", "<table></table>", "Gates", "phase_gate")
    assert _filler_section("<ul>\n<li>a</li>\n</ul>", table) == (
        FILLER_HEAD + '<ul>\n<li>a</li>\n</ul>\n</div>\n<figure class="chart table-figure"><table></table><figcaption class="numbered">'
        '<span class="fig-num">Figure 1.1</span> — Gates</figcaption></figure>\n</section>')


def test_filler_ignored_when_it_cannot_be_numbered(standard_bound, fake_render) -> None:
    """A filler needs a numbered section to follow and a heading the document does not already have: after the contract or
    the front matter, or under an existing section's name, it is ignored."""
    s, p, tmp_path = standard_bound
    plain = _html(s, p, tmp_path)
    for after, heading in (("Master Services Agreement", "Phase gates"), ("Document Version History", "Phase gates"),
                           ("Solutions That Define Success", "Pricing")):
        filler = FillerInsert(after, heading, "<p>g</p>", "g")
        assert _html(s, p, tmp_path, layout=LayoutOverrides(filler=filler)) == plain


def test_remove_spans_only_when_exact_match() -> None:
    md = ("# T\n\n# Overview & Objectives\n\nFirst sentence. Second sentence.\n\nThird paragraph.\n\n"
          "# Issues You Face\n\nSecond sentence.\n")
    layout = LayoutOverrides(remove_spans={"Overview & Objectives": ["Second sentence.", "second sentence.", "Not present."]})
    html = docs._markdown_text_to_print_html(md, TMP, "t", layout=layout)
    overview = _section(html, "Overview & Objectives")
    assert "<p>First sentence.</p>" in overview and "<p>Third paragraph.</p>" in overview and "Second sentence." not in overview
    assert "<p>Second sentence.</p>" in _section(html, "Issues You Face")  # the same words in another section stay
    assert docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(remove_spans={"Pricing": ["First sentence."]})) == docs._markdown_text_to_print_html(md, TMP, "t")


def _spans(md: str, section: str, *spans: str) -> str:
    return docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(remove_spans={section: list(spans)}))


def test_remove_spans_leaves_no_double_space_and_keeps_authored_hard_breaks() -> None:
    """A span taken out of the middle of a line goes with one of the spaces that joined it, never both: two spaces in a row
    print as a forced line break. An authored trailing double space is a hard break and stays."""
    head = "# T\n\n# Overview & Objectives\n\n"
    html = _spans(head + "First sentence. Second sentence. Third sentence.\n", "Overview & Objectives", "Second sentence.")
    assert "<p>First sentence. Third sentence.</p>" in html and "<br>" not in html
    html = _spans(head + "Second sentence. Third sentence.\n", "Overview & Objectives", "Second sentence.")
    assert "<p>Third sentence.</p>" in html and "<br>" not in html
    html = _spans(head + "Line one.  \nLine two. Second sentence.\n", "Overview & Objectives", "Second sentence.")
    assert "<p>Line one.<br> Line two.</p>" in html  # the hard break after "Line one." is the author's and is kept
    html = _spans(head + "A span.\n\nSecond sentence.\n\nAfter.\n", "Overview & Objectives", "Second sentence.")
    assert "<p>A span.</p>" in html and "<p>After.</p>" in html and "Second sentence." not in html


def test_remove_spans_takes_an_emptied_list_item_with_its_text() -> None:
    """A span that is a whole bullet's text removes the bullet: no bare marker is left to print as a paragraph."""
    md = "# T\n\n# Overview & Objectives\n\n- First item.\n- Second sentence.\n- Third item.\n\n1. One.\n2. Another sentence.\n"
    html = _spans(md, "Overview & Objectives", "Second sentence.", "Another sentence.")
    overview = _section(html, "Overview & Objectives")
    assert "<ul>\n<li>First item.</li>\n<li>Third item.</li>\n</ul>" in overview
    assert "<ol>\n<li>One.</li>\n</ol>" in overview and "<p>-</p>" not in overview and "<p>2.</p>" not in overview


def test_levers_keep_the_measurement_marks_where_the_pass_reads_them(standard_bound, fake_render) -> None:
    """With every lever pulled, a measuring render differs from the final one by its sentinel lines alone: a section ends
    with its sentinel (a replaced section, the filler section too) and an inserted figure ends with its own, as its last
    child, numbered after the section's other figures; the wrappers stay balanced."""
    s, p, tmp_path = standard_bound
    filler = FillerInsert("Solutions That Define Success", "How we run the engagement",
                          '<p class="proposed-label">Label.</p><p>A weekly call.</p>', "A weekly call.")
    levers = dict(filler=filler, glance_fit_level=2, inserts=[
        SectionInsert("Pricing", "<svg></svg>", "Share by phase", "pricing_bar"),
        SectionInsert("How we run the engagement", "<table></table>", "Cadence", "cadence"),
        SectionInsert("Executive Summary", "<svg></svg>", "Timeline", "timeline")],
        replaces=[SectionReplace("Overview & Objectives", "<p>Short.</p>", "Short.")])
    plain = _html(s, p, tmp_path, layout=LayoutOverrides(**levers))
    marked = _html(s, p, tmp_path, layout=LayoutOverrides(sentinels=True, **levers))
    assert SENTINEL_LINE.sub("", marked) == plain
    slugs = sentinel_slugs(marked)
    assert slugs.count("how-we-run-the-engagement") == 1 and "how-we-run-the-engagement-fig1" in slugs
    assert slugs.index("how-we-run-the-engagement-fig1") < slugs.index("how-we-run-the-engagement") < slugs.index("scope-limitations-phase-1")
    assert slugs[slugs.index("pricing-fig1") + 1] == "pricing-fig2" and "overview-objectives" in slugs
    assert f"Share by phase</figcaption>\n{sentinel_html('pricing-fig2')}</figure>" in marked
    # An insert placed above the section's closing rule keeps its figure sentinel last in its figure and the section's sentinel last.
    assert (f"Timeline</figcaption>\n{sentinel_html('executive-summary-fig1')}</figure>\n<hr>\n"
            f"{sentinel_html('executive-summary')}\n</section>") in marked
    assert marked.count("<div") == marked.count("</div>") and marked.count("<section") == marked.count("</section>")


def test_markdown_file_unchanged_by_overrides(standard_bound, fake_render) -> None:
    s, p, tmp_path = standard_bound
    client = s.get(Client, p.client_id)
    draft = _bound_draft(s, p)
    before = docs._render_markdown(p, client, [], None, draft, tmp_path)
    path = tmp_path / "unchanged.md"
    path.write_text(before, encoding="utf-8")
    stamp = path.stat().st_mtime_ns
    layout = LayoutOverrides(compact_headings={"Issues You Face"}, glance_fit_level=2,
                             inserts=[SectionInsert("Issues You Face", "<table></table>", "t", "current_future")],
                             replaces=[SectionReplace("Overview & Objectives", "<p>x</p>", "x")],
                             filler=FillerInsert("Solutions That Define Success", "Phase gates", "<p>g</p>", "g"),
                             remove_spans={"Executive Summary": ["Not in the draft."]})
    html = docs._markdown_to_print_html(path, charts=docs._draft_charts(draft), header=HEADER, layout=layout)
    assert "<h2>Phase gates</h2>" in html and '<section class="section glance glance-compact density-dense">' in html
    assert path.read_text(encoding="utf-8") == before and path.stat().st_mtime_ns == stamp
    assert docs._render_markdown(p, client, [], None, draft, tmp_path) == before
