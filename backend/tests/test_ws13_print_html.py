"""WS13 Task 3: the print HTML on the design tokens (cover band, numbered sections, running header and footer, tables,
callouts, numbered figures, preview band, embedded fonts)."""

import base64
import re
from pathlib import Path

from pypdf import PdfWriter

import app.services.design_tokens as dt
import app.services.document_service as docs
from app.models import Client
from app.services import engagement_binding
from app.services.engine_pricing import bind_standard
from app.services.export_check import extract
from app.services.layout.holes import LIMITS
from app.services.proposal_writer_service import EXECUTIVE_SIGNATURE_BLOCK
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_gov import generate, seed, session  # noqa: F401
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.visual_fixtures import place_all, visual_db  # noqa: F401

HEADER = ("LMI Ops", "Lighting Maintenance Inc.")


def _html(s, p, base_dir: Path, **kw) -> str:
    """The print HTML exactly as generate_pdf builds it (charts and approved visuals included)."""
    client = s.get(Client, p.client_id)
    draft = bind_standard(s, p, docs.latest_proposal_draft(s, p.id), charts=True)
    draft = engagement_binding.bind(s, p, draft, charts=True)
    visuals = docs._export_visuals(s, p, client, draft)
    markdown = docs._render_markdown(p, client, [], None, draft, base_dir, visuals=visuals)
    return docs._markdown_text_to_print_html(markdown, base_dir, "t", charts=docs._draft_charts(draft), visuals=visuals,
                                             header=HEADER, **kw)


def _offered_session_and_proposal(offered):
    s, proposal, _run, tmp_path = offered
    return s, proposal, tmp_path


def test_cover_band_structure(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    (docs.LOGO_PATH.parent / "logo-dark.png").write_bytes(docs.LOGO_PATH.read_bytes())
    html = _html(s, p, tmp_path)
    assert '<div class="cover-band">' in html
    assert re.search(r'<img class="logo" src="data:image/png;base64,[^"]+" alt="Hoyack">', html)
    assert html.count('class="eyebrow') == 2 and "Proposal for" in html and "Prepared for" in html
    assert '<div class="cover-foot">' in html and "Confidential · Prepared for" in html
    cover = html[html.index('<section class="cover">'):html.index("</section>")]
    band = cover[:cover.index('<div class="cover-body">')]
    assert re.search(r'<div class="cover-band"><img class="logo" [^>]+><p class="eyebrow">Proposal for</p><div class="accent">'
                     r'</div><h1 class="proposal-title">LMI Automation</h1><p class="cover-sub">Version 1.0</p></div>', band)
    body = cover[cover.index('<div class="cover-body">'):cover.index('<div class="cover-foot">')]
    assert body.startswith('<div class="cover-body"><p class="eyebrow muted">Prepared for</p>'
                           '<p class="brand-line">Lighting Maintenance Inc.</p>')
    assert '<p class="cover-prepared">' in body and '<p class="cover-url">' in body and "Proposal For" not in cover
    assert re.search(r'<p class="cover-date">Prepared [A-Z][a-z]+ \d+, \d{4}</p></div>$', body)
    assert cover.endswith('<div class="cover-foot"><div>www.hoyack.com</div>'
                          '<div>Confidential · Prepared for Lighting Maintenance Inc.</div></div>')
    # The extractor reads the foot's two ends as separate lines, not "www.hoyack.comConfidential".
    lines = [line for section in extract.from_print_html(html).sections for line in section.text.splitlines()]
    assert "www.hoyack.com" in lines and "Confidential · Prepared for Lighting Maintenance Inc." in lines
    assert not any("hoyack.comConfidential" in line for line in lines)


def test_band_has_no_logo_without_the_dark_one(standard_bound) -> None:
    """As in Word: without logo-dark.png beside the light logo the navy band carries no logo (never black on navy)."""
    s, p, tmp_path = standard_bound
    assert not docs.LOGO_PATH.with_name("logo-dark.png").exists() and docs.LOGO_PATH.exists()
    html = _html(s, p, tmp_path)
    band = html[html.index('<div class="cover-band">'):html.index('<div class="cover-body">')]
    assert '<img class="logo"' not in band and band.startswith('<div class="cover-band"><p class="eyebrow">Proposal for</p>')


def test_cover_band_uses_the_dark_logo_when_it_sits_beside_the_light_one(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    dark = b"\x89PNG\r\n\x1a\n dark logo stand-in"
    (docs.LOGO_PATH.parent / "logo-dark.png").write_bytes(dark)
    html = _html(s, p, tmp_path)
    assert f'<img class="logo" src="data:image/png;base64,{base64.b64encode(dark).decode()}" alt="Hoyack">' in html


def test_cover_art_sits_between_band_and_body(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    html = _html(s, p, visual_db.tmp_path)
    assert re.search(r'<div class="cover-band with-art">.*?</div><img class="cover-art" [^>]+><div class="cover-body">', html)
    assert ".cover-band.with-art" in html and "img.logo:has(+ img.cover-art)" not in html


def test_section_numbers_in_order_and_not_on_msa(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    html = _html(s, p, tmp_path)
    nums = re.findall(r'<h1><span class="num">(\d+)</span>', html)
    assert nums == [str(i) for i in range(1, len(nums) + 1)] and nums[0] == "1"
    assert re.findall(r'<h1><span class="num">\d+</span> ([^<]+)</h1>', html) == [
        "Engagement at a Glance", "Overview &amp; Objectives", "Issues You Face", "Solutions That Define Success",
        "Scope Limitations (Phase 1)", "Pricing", "Executive Summary"]
    msa = html.index("<h1>Master Services Agreement</h1>")
    assert '<span class="num">' not in html[msa:]
    assert "<h1>Table of Contents</h1>" in html and "<h1>Document Version History</h1>" in html
    assert "<td>6  Pricing</td>" in html and "<td>Document Version History</td>" in html
    assert "<td>Master Services Agreement</td>" in html


def test_sections_carry_their_density(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    html = _html(s, p, tmp_path)
    assert '<section class="section glance density-dense">' in html
    assert '<section class="section pricing density-body">' in html
    assert re.search(r'<section class="section scope( compact)? density-dense">', html)
    assert re.search(r'<section class="section( compact)? density-body">\n<div class="keep-with-next">\n<h1><span class="num">2</span> Overview', html)
    assert '<section class="msa density-legal">' in html
    assert '<section class="toc">' in html and '<section class="version-history">' in html


def test_header_footer_margin_boxes_and_escaping() -> None:
    html = docs._markdown_text_to_print_html("# A \"quoted\" title\n\n# Pricing\n\nx", Path("/tmp"), "t",
                                             header=('A "quoted" </style> title', "C"))
    assert '@top-left { content: "A \\"quoted\\"  title"' in html.replace("\n", " ")
    assert '@top-right { content: "Confidential · Prepared for C"' in html
    assert '@bottom-left { content: "Hoyack, LLC · Confidential"' in html
    assert 'content: "Page " counter(page) " of " counter(pages)' in html
    assert "</style></style>" not in html and html.count("</style>") == 1 and "@page :first" in html


def test_no_header_means_empty_margin_strings() -> None:
    html = docs._markdown_text_to_print_html("# T\n\n# Pricing\n\nx", Path("/tmp"), "t")
    assert '@top-left { content: ""' in html and '@top-right { content: ""' in html


def test_tables_alignment_total_and_repeating_header(offered) -> None:
    s, p, tmp_path = _offered_session_and_proposal(offered)
    html = _html(s, p, tmp_path)
    assert '<td class="r">' in html and '<th class="r">' in html and '<tr class="total"><td>Total</td>' in html
    assert "thead { display: table-header-group; }" in html and "table.long { page-break-inside: auto; }" in html


def test_table_markup_from_alignment_rows() -> None:
    rows = "\n".join(f"| M{i} | {i} |" for i in range(13))
    html = docs._parse_markdown(f"# T\n\n# Pricing\n\n| Item | Hours |\n| --- | ---: |\n| A | 1 |\n| Total | 1 |\n\n"
                                f"| Item | Hours |\n| :--- | ---: |\n{rows}\n", Path("/tmp"))
    assert ('<table>\n<thead><tr><th>Item</th><th class="r">Hours</th></tr></thead>\n<tbody>\n'
            '<tr><td>A</td><td class="r">1</td></tr>\n<tr class="total"><td>Total</td><td class="r">1</td></tr>\n'
            '</tbody></table>') in html
    assert html.count('<table class="long">') == 1
    assert '<tr class="total">' not in html.split('<table class="long">')[1]


def test_callouts_wrap_terms_and_support_but_text_is_unchanged(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    html = _html(s, p, tmp_path)
    assert html.count('<div class="callout">') >= 2
    assert '<span class="callout-label">Payment terms:</span>' in html
    assert '<span class="callout-label">Ongoing support (optional):</span>' in html
    text = extract.from_print_html(html)
    assert any("Payment terms: Hoyack will invoice" in s.text for s in text.sections)
    assert any("Ongoing support (optional): Hoyack provides" in s.text for s in text.sections)


def test_callout_bullet_replaces_the_bullet() -> None:
    html = docs._parse_markdown("# T\n\n# Pricing\n\n- One\n- Payment terms: **net** 15.\n- Two\n", Path("/tmp"))
    assert ('<ul>\n<li>One</li>\n</ul>\n</div>\n<div class="callout"><p><span class="callout-label">Payment terms:</span> '
            '<strong>net</strong> 15.</p></div>\n<ul>\n<li>Two</li>\n</ul>') in html


def test_figure_numbers_restart_per_section(standard_bound, fake_render) -> None:
    s, p, tmp_path = standard_bound
    place_all(s, p)
    html = _html(s, p, tmp_path)
    assert re.findall(r'<span class="fig-num">Figure (\d+\.\d+)</span>', html) == ["1.1", "6.1"]
    assert re.search(r'<figure class="chart"><svg[^>]*>.*?</svg><figcaption class="numbered"><span class="fig-num">Figure 6\.1</span> — ', html)
    assert html.count('<figcaption class="numbered"><span class="fig-num">') == 2
    assert "Figure" not in html[html.index('<img class="cover-art"'):html.index('<div class="cover-body">')]


def test_preview_uses_font_route_and_static_band(standard_bound) -> None:
    s, p, _ = standard_bound
    html = docs.render_preview_html(s, p.id)
    assert "/api/v1/assets/fonts/" in html and "data:font/" not in html
    band = '<div class="preview-band">LMI Automation · Confidential · Prepared for Lighting Maintenance Inc.</div>'
    assert html.count(band) == html.count("<section ") - 1
    assert band not in html[:html.index('<section class="toc">')]
    assert '<section class="section pricing density-body">\n' + band + '\n<div class="keep-with-next">\n<h1><span class="num">' in html


def test_print_html_embeds_fonts(standard_bound, tmp_path, monkeypatch) -> None:
    s, p, _ = standard_bound
    printed: list[str] = []

    def fake_print(html_path: Path, pdf_path: Path) -> None:
        printed.append(html_path.read_text(encoding="utf-8"))
        writer = PdfWriter()
        writer.add_blank_page(612, 792)
        with open(pdf_path, "wb") as handle:
            writer.write(handle)

    monkeypatch.setattr(docs, "_render_html_to_pdf", fake_print)
    docs.generate_pdf(s, p.id, force=True, output_dir=tmp_path / "pdf", persist=False)
    assert 2 <= len(printed) <= LIMITS.max_renders  # the blank page the fake prints measures no section: two renders, as it happens
    for html in printed:
        assert html.count("data:font/ttf;base64,") == 5 and "/api/v1/assets/fonts/" not in html
        assert '@top-left { content: "LMI Automation"' in html
        assert '@top-right { content: "Confidential · Prepared for Lighting Maintenance Inc."' in html


def test_no_callouts_inside_the_msa(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    html = _html(s, p, tmp_path)
    contract = html[html.index("<h1>Master Services Agreement</h1>"):]
    assert "Payment terms:" in contract and '<div class="callout">' not in contract
    assert '<div class="callout">' in html[:html.index("<h1>Master Services Agreement</h1>")]


def _glance(html: str) -> str:
    glance = html[html.index('<section class="section glance'):]
    return glance[:glance.index("</section>")]


def test_glance_terms_and_support_are_two_callouts(standard_bound) -> None:
    """The frozen Markdown joins "Payment terms: ..." and "Ongoing support (optional): ..." into one glance paragraph;
    it prints as two consecutive cards after the glance tables, each reading "Label: body"."""
    s, p, tmp_path = standard_bound
    glance = _glance(_html(s, p, tmp_path))
    after_tables = glance[glance.rindex("</table>") + len("</table>"):].lstrip()
    assert re.match(r'<div class="callout"><p><span class="callout-label">Payment terms:</span> Hoyack will invoice [^<]+'
                    r'</p></div>\n<div class="callout"><p><span class="callout-label">Ongoing support \(optional\):</span> '
                    r'Hoyack provides [^<]+</p></div>', after_tables)
    terms = after_tables[:after_tables.index("</div>")]
    assert "Ongoing support" not in terms
    text = extract.from_print_html(glance).sections[0].text
    assert re.search(r"^Payment terms: Hoyack will invoice .*Invoices are due within 15 days\.$", text, re.M)
    assert re.search(r"^Ongoing support \(optional\): Hoyack provides ", text, re.M)


def test_split_callout() -> None:
    joined = dt.Callout("Payment terms:", "Net 15. Ongoing support (optional): 15% a year.")
    assert dt.split_callout(joined) == [dt.Callout("Payment terms:", "Net 15."),
                                        dt.Callout("Ongoing support (optional):", "15% a year.")]
    assert dt.split_callout(dt.Callout("Payment terms:", "Net 15.")) == [dt.Callout("Payment terms:", "Net 15.")]
    glued = dt.Callout("Payment terms:", "Net 15 (see SupportOngoing support (optional): x).")  # not at a word start
    assert dt.split_callout(glued) == [glued]


def _with_authored_headings(monkeypatch) -> None:
    """The latest draft's Solutions body carries two authored top-level headings (`# Foo` first, `# Bar` last)."""
    real = docs.latest_proposal_draft

    def latest(session, proposal_id):
        draft = real(session, proposal_id)
        body = f"# Foo\n\n{draft.solutions_that_define_success}\n\n# Bar\n\nMore.\n"
        return draft.model_copy(update={"solutions_that_define_success": body})

    monkeypatch.setattr(docs, "latest_proposal_draft", latest)


def test_authored_heading_in_a_body_takes_no_number(standard_bound, fake_render, monkeypatch) -> None:
    """Only TOC sections are numbered: an authored `# ` line inside Solutions prints unnumbered, Pricing keeps its
    number, and the Solutions figures keep counting in Solutions (the heading does not reset them)."""
    s, p, tmp_path = standard_bound
    place_all(s, p)
    before = re.findall(r'<h1><span class="num">(\d+)</span> ([^<]+)</h1>', _html(s, p, tmp_path))
    _with_authored_headings(monkeypatch)
    html = _html(s, p, tmp_path)
    assert "<h1>Foo</h1>" in html and "<h1>Bar</h1>" in html
    assert re.findall(r'<h1><span class="num">(\d+)</span> ([^<]+)</h1>', html) == before
    assert re.findall(r'<span class="fig-num">Figure (\d+\.\d+)</span>', html) == ["1.1", "6.1"]


def test_msa_with_a_non_standard_title_keeps_its_articles_unnumbered(standard_bound) -> None:
    from tests.test_msa_2026 import TEMPLATE

    s, p, tmp_path = standard_bound
    (tmp_path / "MSA-2026.md").write_text(TEMPLATE.replace(
        "# **Master Services Agreement**", "# **Master Services Agreement (2026)**\n\n# **1  Definitions**\n\nTerms."))
    html = _html(s, p, tmp_path)
    assert "<h1>Master Services Agreement (2026)</h1>" in html and "<h1>1  Definitions</h1>" in html
    assert "<h1>Exhibit A Statement of Work</h1>" in html
    numbered = re.findall(r'<h1><span class="num">\d+</span> ([^<]+)</h1>', html)
    assert numbered[-1] == "Executive Summary" and len(numbered) == 7


def test_print_html_embeds_fonts_by_default() -> None:
    """A caller that forgets fonts still embeds them (never a silent Arial fallback); the preview passes the routes."""
    html = docs._markdown_text_to_print_html("# T\n\n# Pricing\n\nx", Path("/tmp"), "t")
    assert html.count("data:font/ttf;base64,") == 5
    assert "data:font/" not in docs._markdown_text_to_print_html("# T\n\nx", Path("/tmp"), "t",
                                                                   fonts=dt.font_face_css("url"))


def test_running_header_rule_has_a_gap_above_the_body() -> None:
    css = dt.print_css(preview=False, charts=False, visuals=False, header_left="T", header_right="C", footer_left="F", fonts="")
    top_left = css[css.index("@top-left {"):css.index("}", css.index("@top-left {"))]
    assert f"margin-bottom: {dt.HEADER_GAP_PT}pt;" in top_left and dt.HEADER_GAP_PT >= 6
    assert "border-bottom: 0.75pt solid" in top_left


def test_mid_table_total_rows_are_styled() -> None:
    html = docs._parse_markdown("# T\n\n# Pricing\n\n| Item | Hours |\n| --- | ---: |\n| A | 1 |\n| Total | 1 |\n"
                                "| B | 2 |\n| Total | 3 |\n", Path("/tmp"))
    assert html.count('<tr class="total">') == 2


def test_heading_and_first_block_share_keep_class() -> None:
    """A heading and its first block (paragraph, list or table) print as one unit: one keep-with-next wrapper that
    closes after the first block; a sub-heading stays inside its parent's unit; the cover and the TOC get none."""
    html = docs._parse_markdown("# T\n\n# Pricing\n\nIntro.\n\nMore.\n\n## Sub\n\n- a\n- b\n\nAfter.\n", Path("/tmp"))
    assert ('<section class="section pricing density-body">\n<div class="keep-with-next">\n'
            '<h1><span class="num">1</span> Pricing</h1>\n<p>Intro.</p>\n</div>\n<p>More.</p>\n'
            '<div class="keep-with-next">\n<h2>Sub</h2>\n<ul>\n<li>a</li>\n<li>b</li>\n</ul>\n</div>\n<p>After.</p>') in html
    assert '<div class="keep-with-next">' not in html[:html.index('<section class="section pricing')]
    nested = docs._parse_markdown("# T\n\n# Pricing\n\n## Sub\n\nText.\n", Path("/tmp"))
    assert '<div class="keep-with-next">\n<h1><span class="num">1</span> Pricing</h1>\n<h2>Sub</h2>\n<p>Text.</p>\n</div>' in nested
    assert nested.count('<div class="keep-with-next">') == 1
    css = dt.print_css(preview=False, charts=False, visuals=False, header_left="T", header_right="C", footer_left="F", fonts="")
    assert dt.KEEP_RULES_CSS in css
    assert ".keep-with-next, .keep-together { break-inside: avoid; page-break-inside: avoid; }" in css
    assert "h1 + p, h1 + ul, h1 + ol, h1 + table, h2 + p, h2 + ul, h2 + ol, h2 + table, h3 + p, h3 + ul, h3 + ol, h3 + table" in css
    # a heading whose first block is a long table must not be wrapped in an avoid-break unit: that would jump the whole table
    # and leave a hole, overriding the long table's split with a repeated header (task-3 review A1)
    assert ".keep-with-next:has(table.long) { break-inside: auto; page-break-inside: auto; }" in css


def test_signature_block_kept_together() -> None:
    """The Executive Summary's signature block, the MSA's Signatures block (both parties through their Date lines) and
    the Statement of Work's Approval block never split across pages."""
    html = docs._parse_markdown("# T\n\n# Executive Summary\n\nThanks.\n\n" + EXECUTIVE_SIGNATURE_BLOCK + "\n", Path("/tmp"))
    assert '<div class="signature-block keep-together">\n<p>-Brandon Cross</p>' in html
    msa = ("# T\n\n# Master Services Agreement\n\nTerms.\n\n# Signatures\n\nIN WITNESS WHEREOF.\n\n## Client\n\nBy: ____\n\n"
           "Date: ____\n\n## Hoyack LLC\n\nBy: ____\n\nDate: ____\n\n# Exhibit A Statement of Work\n\nProject: X\n\n"
           "## Approval\n\nClient signature: ____ Date: ____\n\nHoyack signature: ____ Date: ____\n")
    html = docs._parse_markdown(msa, Path("/tmp"))
    assert ('<div class="keep-together">\n<h1>Signatures</h1>\n<p>IN WITNESS WHEREOF.</p>\n<h2>Client</h2>\n<p>By: ____</p>\n'
            '<p>Date: ____</p>\n<h2>Hoyack LLC</h2>\n<p>By: ____</p>\n<p>Date: ____</p>\n</div>\n'
            '<div class="keep-with-next">\n<h1>Exhibit A Statement of Work</h1>\n<p>Project: X</p>\n</div>') in html
    assert ('<div class="keep-together keep-with-previous">\n<h2>Approval</h2>\n<p>Client signature: ____ Date: ____</p>\n'
            '<p>Hoyack signature: ____ Date: ____</p>\n</div>\n</section>') in html
    assert docs.KEPT_BLOCK_HEADINGS == {"Signatures": (1, False), "Approval": (2, True)}


def test_glance_tail_kept_together(standard_bound) -> None:
    """The glance tail (Assumptions and Out of scope) is one kept unit that closes with the section."""
    s, p, tmp_path = standard_bound
    glance = _glance(_html(s, p, tmp_path))
    tail = glance[glance.index('<div class="keep-together">'):]
    assert tail.startswith('<div class="keep-together">\n<p><strong>Assumptions</strong></p>\n<ul>')
    assert "<strong>Out of scope</strong>" in tail and tail.rstrip().endswith("</div>")
    assert glance.count('<div class="keep-together">') == 1


def test_schedule_heading_kept_with_table(offered) -> None:
    """Engine Pricing: "### Schedule and key dates" and its key-dates table are one unit."""
    s, p, tmp_path = _offered_session_and_proposal(offered)
    html = _html(s, p, tmp_path)
    assert re.search(r'<div class="keep-with-next">\n<h3>Schedule and key dates</h3>\n<table[^>]*>\n<thead>.*?</tbody></table>\n</div>',
                     html, re.S)


def test_gov_css_has_keep_rules(session, fake_render) -> None:
    """Gov documents get the same break rules; their renderer emits no classes, so the adjacency rules do the work."""
    proposal = seed(session)
    generate(session, proposal)
    html = docs.render_preview_html(session, proposal.id)
    assert dt.KEEP_RULES_CSS.strip() in html and "h2 + p, h2 + ul, h2 + ol, h2 + table" in html


def test_gov_css_has_no_keep_rules_when_break_rules_are_off(session, fake_render, monkeypatch) -> None:
    proposal = seed(session)
    generate(session, proposal)
    monkeypatch.setattr(dt, "BREAK_RULES_ENABLED", False)
    html = docs.render_preview_html(session, proposal.id)
    assert dt.KEEP_RULES_CSS.strip() not in html and "h2 + p, h2 + ul, h2 + ol, h2 + table" not in html


def test_keep_unit_closes_after_a_list_that_swallowed_a_text_line() -> None:
    """The parser emits a line that follows list items with no blank line inside the open list: the heading's unit ends
    with the list, never in the middle of it (a stray </div> there would cut the remaining items out of the <ul>)."""
    html = docs._parse_markdown("# T\n\n# Pricing\n\n- a\nlazy text\n- b\n\nAfter.\n", Path("/tmp"))
    section = html[html.index('<section class="section pricing'):]
    assert section.count('<div class="keep-with-next">') == 1
    assert section.index("<li>b</li>") < section.index("</ul>") < section.index("</div>") < section.index("<p>After.</p>")


SOW_TAIL = ("# T\n\n# Master Services Agreement\n\nTerms.\n\n# Signatures\n\nIN WITNESS WHEREOF.\n\n## Client\n\nBy: ____\n\n"
            "# Exhibit A Statement of Work\n\nProject: X\n\n### Schedule A-2 — Fees\n\nThe fees below.\n\n"
            "| Item | Amount |\n| --- | ---: |\n| Build | $1,000 |\n\n## Approval\n\nClient signature: ____ Date: ____\n")


def test_approval_keeps_with_the_block_before_it_and_signatures_does_not() -> None:
    """rc.3 §3.6 (D4): the Approval block pulls the block before it onto its page; Signatures stays a plain kept block."""
    html = docs._parse_markdown(SOW_TAIL, Path("/tmp"))
    assert '<div class="keep-together keep-with-previous">\n<h2>Approval</h2>\n<p>Client signature: ____ Date: ____</p>\n</div>' in html
    assert '<div class="keep-together">\n<h1>Signatures</h1>' in html and html.count("keep-with-previous") == 1
    assert docs.KEPT_BLOCK_HEADINGS == {"Signatures": (1, False), "Approval": (2, True)}


def test_schedule_heading_and_intro_sit_right_before_their_table() -> None:
    """rc.3 §3.7: the schedule's heading and intro are one keep-with-next unit and the table follows it directly, so the
    `.keep-with-next + table` rule holds the table's first row on the unit's page."""
    html = docs._parse_markdown(SOW_TAIL, Path("/tmp"))
    assert '<div class="keep-with-next">\n<h3>Schedule A-2 — Fees</h3>\n<p>The fees below.</p>\n</div>\n<table>\n' in html


def test_keep_with_previous_and_table_rules_follow_the_break_rules_switch(monkeypatch) -> None:
    css = dt.break_rules_css()
    assert ".keep-with-previous { break-before: avoid; page-break-before: avoid; }" in css
    assert ".keep-with-next + table { break-before: avoid; page-break-before: avoid; }" in css
    monkeypatch.setattr(dt, "BREAK_RULES_ENABLED", False)
    assert dt.break_rules_css() == "" and "keep-with-previous {" not in dt.print_css(
        preview=False, charts=False, visuals=False, header_left="T", header_right="C", footer_left="F", fonts="")


def test_heading_number_is_followed_by_a_space() -> None:
    """rc.3 §3.13: "3Issues You Face" in text extraction becomes "3 Issues You Face"; the margin after the number shrinks to 3pt."""
    assert docs._h1_html("Issues You Face", 3) == '<h1><span class="num">3</span> Issues You Face</h1>'
    assert docs._h1_html("Table of Contents", None) == "<h1>Table of Contents</h1>"
    css = dt.print_css(preview=False, charts=False, visuals=False, header_left="T", header_right="C", footer_left="F", fonts="")
    assert re.search(r"h1 \.num \{[^}]*margin-right: 3pt;", css)


def test_scope_intro_never_carries_the_title(standard_bound) -> None:
    """rc.3 §3.13 (bid 24): the title pasted into the scope lead-in read as one run-on sentence."""
    s, p, tmp_path = standard_bound
    assert docs._default_scope_intro(p) == docs.SCOPE_INTRO == "Phase 1 covers the smallest useful version of the work:"
    assert not any(p.title in item for item in docs._default_scope_items(p))
    scope = _html(s, p, tmp_path).split("Scope Limitations (Phase 1)</h1>", 1)[1].split("</section>", 1)[0]
    assert docs.SCOPE_INTRO in scope and p.title not in scope
