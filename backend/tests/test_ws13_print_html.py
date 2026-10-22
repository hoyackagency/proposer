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
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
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
    html = _html(s, p, tmp_path)
    assert '<div class="cover-band">' in html and "logo-dark" not in html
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
    assert cover.endswith('<div class="cover-foot"><span>www.hoyack.com</span>'
                          '<span>Confidential · Prepared for Lighting Maintenance Inc.</span></div>')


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
    assert re.findall(r'<h1><span class="num">\d+</span>([^<]+)</h1>', html) == [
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
    assert re.search(r'<section class="section( compact)? density-body">\n<h1><span class="num">2</span>Overview', html)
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
    assert ('<ul>\n<li>One</li>\n</ul>\n<div class="callout"><p><span class="callout-label">Payment terms:</span> '
            '<strong>net</strong> 15.</p></div>\n<ul>\n<li>Two</li>\n</ul>') in html


def test_figure_numbers_restart_per_section(standard_bound, fake_render) -> None:
    s, p, tmp_path = standard_bound
    place_all(s, p)
    html = _html(s, p, tmp_path)
    assert re.findall(r'<span class="fig-num">Figure (\d+\.\d+)</span>', html) == ["1.1", "4.1", "4.2", "6.1", "6.2"]
    assert '<figcaption class="numbered"><span class="fig-num">Figure 4.1</span> — Concept: Caption for concept_1</figcaption>' in html
    assert re.search(r'<figure class="chart"><svg[^>]*>.*?</svg><figcaption class="numbered"><span class="fig-num">Figure 6\.1</span> — ', html)
    assert html.count('<figcaption class="numbered"><span class="fig-num">') == 5
    for banner in re.finditer(r'<figure class="visual visual-banner">.*?</figure>', html):
        assert "Figure" not in banner.group(0)
    assert "Figure" not in html[html.index('<img class="cover-art"'):html.index('<div class="cover-body">')]


def test_preview_uses_font_route_and_static_band(standard_bound) -> None:
    s, p, _ = standard_bound
    html = docs.render_preview_html(s, p.id)
    assert "/api/v1/assets/fonts/" in html and "data:font/" not in html
    band = '<div class="preview-band">LMI Automation · Confidential · Prepared for Lighting Maintenance Inc.</div>'
    assert html.count(band) == html.count("<section ") - 1
    assert band not in html[:html.index('<section class="toc">')]
    assert '<section class="section pricing density-body">\n' + band + '\n<h1><span class="num">' in html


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
    assert len(printed) == 2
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


def test_docx_toc_layout_print_uses_the_real_fonts(standard_bound, monkeypatch) -> None:
    s, p, tmp_path = standard_bound
    calls: list[dict] = []
    real = docs._markdown_to_print_html

    def recording(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(docs, "_markdown_to_print_html", recording)
    monkeypatch.setattr(docs, "_render_html_to_pdf", lambda html_path, pdf_path: None)
    client = s.get(Client, p.client_id)
    docs._build_toc_pages_from_pdf_layout(p, client, [], None, docs.latest_proposal_draft(s, p.id), tmp_path, "toc")
    assert len(calls) == 1 and "data:font/ttf;base64," in calls[0]["fonts"]
    assert calls[0]["header"] == ("LMI Automation", "Lighting Maintenance Inc.")
