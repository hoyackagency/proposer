"""Task 4: page measurement for the layout pass: invisible sentinels in the pass-1 HTML, read back with pypdf."""

import re
import shutil
import tempfile
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ContentStream, DictionaryObject, NameObject

import app.services.design_tokens as dt
import app.services.document_service as docs
from app.models import Client
from app.services import engagement_binding
from app.services.charts import render
from app.services.charts.render import ChartImage
from app.services.engagement import GLANCE_HEADING
from app.services.engine_pricing import bind_standard
from app.services.layout.measure import PAGE_BODY_BOTTOM_IN, PAGE_BODY_TOP_IN, SENTINEL_PREFIX, LayoutMeasure, PageFill, SectionEnd, measure_pdf, sentinel_html
from app.services.layout.overrides import LayoutOverrides
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401

needs_chromium = pytest.mark.skipif(render.find_chromium() is None, reason="no Chromium")
BODY_IN = PAGE_BODY_BOTTOM_IN - PAGE_BODY_TOP_IN  # 9.40


@pytest.fixture
def pdf_dir():
    """Snap Chromium cannot see pytest's private /tmp, so PDF tests render under tests/ and clean up."""
    directory = Path(tempfile.mkdtemp(prefix="layout-pdf-", dir=Path(__file__).resolve().parent))
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


def test_sentinel_html_is_invisible_and_prefixed() -> None:
    """One zero-height block of 1 pt white text: it moves no content (recon document.md §4.5: page count unchanged),
    reaches the PDF text layer with its position, and names its slug after the prefix."""
    assert SENTINEL_PREFIX == "LAYOUTMARK"
    assert sentinel_html("overview-objectives") == (
        '<div class="layout-sentinel" aria-hidden="true" style="margin:0;padding:0;height:0;overflow:visible;'
        'line-height:0;font-size:1pt;color:#fff">LAYOUTMARK-overview-objectives</div>')
    assert "LAYOUTMARK-a&amp;b" in sentinel_html("a&b")
    assert PAGE_BODY_TOP_IN == dt.PAGE.top_in == 0.75
    assert PAGE_BODY_BOTTOM_IN == pytest.approx(11 - dt.PAGE.bottom_in) == 10.15
    assert PageFill(1, 0.5, ("Pricing",)).sections == ("Pricing",) and SectionEnd("Pricing", 1, 2.0).y_in == 2.0
    assert LayoutMeasure(1, (PageFill(1, 0.0, ()),), ()).page_count == 1


def _fake_pdf(path: Path, pages: list[list[tuple]]) -> Path:
    """A PDF whose text runs sit at known heights: (text, y_in) or (text, y_in, True) for an identity-matrix run."""
    writer = PdfWriter()
    for runs in pages:
        page = writer.add_blank_page(612, 792)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        ops = []
        for text, y_in, *identity in runs:
            y_pt = 792 - y_in * 72
            if identity:
                ops.append(f"q 1 0 0 1 72 {y_pt:.2f} cm BT /F1 10 Tf ({text}) Tj ET Q")
            else:
                ops.append(f"BT /F1 10 Tf 1 0 0 1 72 {y_pt:.2f} Tm ({text}) Tj ET")
        content = ContentStream(None, writer)
        content.set_data("\n".join(ops).encode("latin-1"))
        page.replace_contents(content)
    with open(path, "wb") as handle:
        writer.write(handle)
    return path


SENTINELS = {"overview-objectives": "Overview & Objectives", "issues-you-face": "Issues You Face",
             "solutions-that-define-success": "Solutions That Define Success"}


def test_measure_reads_fill_and_section_ends_from_fake_pdf(tmp_path) -> None:
    """Fill = (lowest body ink - 0.75) / 9.40 with sentinels counting as ink; header and footer boxes outside the body
    band are ignored; a section's end is its own sentinel (a figure sentinel is ink, not an end); a page lists the
    section that ends on it, the open section carried over, and the next section when ink lies below the last sentinel."""
    pdf = _fake_pdf(tmp_path / "fake.pdf", [
        [("Confidential · Prepared for X", 0.57), ("Body text", 2.0), ("LAYOUTMARK-overview-objectives", 5.5), ("Page 1 of 4", 10.33)],
        [("Issues body", 1.5), ("Page 2 of 4", 10.33)],
        [("LAYOUTMARK-issues-you-face", 4.0), ("Solutions body", 6.0)],
        [("LAYOUTMARK-solutions-that-define-success-fig1", 3.0), ("Caption", 3.2), ("LAYOUTMARK-solutions-that-define-success", 9.9)],
    ])
    measure = measure_pdf(pdf, SENTINELS)
    assert isinstance(measure, LayoutMeasure) and measure.page_count == 4
    assert [p.page for p in measure.pages] == [1, 2, 3, 4]
    assert [p.fill for p in measure.pages] == pytest.approx([(5.5 - 0.75) / BODY_IN, (1.5 - 0.75) / BODY_IN,
                                                             (6.0 - 0.75) / BODY_IN, (9.9 - 0.75) / BODY_IN], abs=1e-3)
    assert [p.sections for p in measure.pages] == [("Overview & Objectives",), ("Issues You Face",),
                                                   ("Issues You Face", "Solutions That Define Success"),
                                                   ("Solutions That Define Success",)]
    assert [(e.heading, e.page) for e in measure.sections] == [("Overview & Objectives", 1), ("Issues You Face", 3),
                                                               ("Solutions That Define Success", 4)]
    assert [e.y_in for e in measure.sections] == pytest.approx([5.5, 4.0, 9.9], abs=1e-3)


def test_measure_ignores_identity_matrix_runs(tmp_path) -> None:
    """Chromium emits the Teko headings and the right-aligned header box with an identity text matrix; such a run is
    not ink (left alone it would read mid-page here and lift the fill from 0.08 to 0.50). A blank page is fill 0, no section."""
    pdf = _fake_pdf(tmp_path / "ghost.pdf", [[("LAYOUTMARK-overview-objectives", 1.0), ("Issues body", 1.5), ("Ghost heading", 5.44, True)],
                                             [("LAYOUTMARK-issues-you-face", 2.0)]])
    measure = measure_pdf(pdf, SENTINELS)
    assert measure.pages[0].fill == pytest.approx((1.5 - 0.75) / BODY_IN, abs=1e-3)
    assert measure.pages[0].sections == ("Overview & Objectives", "Issues You Face") and measure.pages[1].sections == ("Issues You Face",)
    blank = measure_pdf(_fake_pdf(tmp_path / "blank.pdf", [[]]), SENTINELS)
    assert blank.pages == (PageFill(1, 0.0, ()),) and blank.sections == ()


def test_measure_keeps_a_sentinel_clamped_to_the_page_bottom(tmp_path) -> None:
    """A zero-height sentinel after a block that ends at the page bottom is clamped to the bottom edge with its 1 pt
    baseline a hair below it (Chromium: 10.156 in against the 10.15 in body bottom; the standard_bound fixture's Pricing
    section ends there), and Chromium does not paint a glyph that lies wholly below the edge: the text layer reads
    LAYOUTMARKoverviewobjectives for LAYOUTMARK-overview-objectives. It is still its section's end and still ink. The
    footer box (10.33 in) stays out."""
    pdf = _fake_pdf(tmp_path / "edge.pdf", [[("Body", 9.0), ("LAYOUTMARKoverviewobjectives", 10.156), ("Page 1 of 1", 10.33)]])
    measure = measure_pdf(pdf, SENTINELS)
    assert [(e.heading, e.page) for e in measure.sections] == [("Overview & Objectives", 1)]
    assert measure.sections[0].y_in == pytest.approx(10.156, abs=1e-3) and measure.pages[0].fill == 1.0
    assert measure_pdf(_fake_pdf(tmp_path / "footer.pdf", [[("Body", 9.0), ("Page 1 of 1", 10.33)]]), SENTINELS).pages[0].fill \
        == pytest.approx((9.0 - 0.75) / BODY_IN, abs=1e-3)


_BLOCKS_HTML = f"""<!doctype html><html><head><meta charset="utf-8"><style>
@page {{ size: Letter; margin: {dt.PAGE.top_in}in {dt.PAGE.side_in}in {dt.PAGE.bottom_in}in {dt.PAGE.side_in}in; }}
body {{ margin: 0; font: 10.5pt Arial; }}
.section {{ break-before: page; }}
</style></head><body>
<section class="section"><div style="height:3in;margin:0"></div>{sentinel_html("a-fig1")}<div style="height:0.5in;margin:0"></div>{sentinel_html("a")}</section>
<section class="section"><div style="height:1in;margin:0"></div>{sentinel_html("b")}</section>
</body></html>"""


@needs_chromium
def test_measure_real_render_matches_expected_within_0_02in(pdf_dir) -> None:
    """Through the production printer: a 3 in block, a figure sentinel, a 0.5 in block and the section sentinel put the
    section's end at 0.75 + 3.5 = 4.25 in; the second section's sentinel sits at 1.75 in (probed: 4.25 / 1.75 exactly)."""
    html_path, pdf_path = pdf_dir / "blocks.html", pdf_dir / "blocks.pdf"
    html_path.write_text(_BLOCKS_HTML, encoding="utf-8")
    docs._render_html_to_pdf(html_path, pdf_path)
    measure = measure_pdf(pdf_path, {"a": "A", "b": "B"})
    assert measure.page_count == 2
    assert [(e.heading, e.page) for e in measure.sections] == [("A", 1), ("B", 2)]
    assert measure.sections[0].y_in == pytest.approx(4.25, abs=0.02) and measure.sections[1].y_in == pytest.approx(1.75, abs=0.02)
    assert measure.pages[0].fill == pytest.approx((4.25 - 0.75) / BODY_IN, abs=0.02 / BODY_IN)
    assert measure.pages[1].fill == pytest.approx((1.75 - 0.75) / BODY_IN, abs=0.02 / BODY_IN)
    assert [p.sections for p in measure.pages] == [("A",), ("B",)]


SENTINEL_LINE = re.compile(r'\n<div class="layout-sentinel"[^<]*</div>')


def test_final_html_has_no_sentinels(standard_bound, fake_render, tmp_path, monkeypatch) -> None:
    """Sentinels exist only in a render that asks for them (pass 1): one per closed <section> but the cover, one at the end
    of every figure, each resolvable through _sentinel_map, and nothing else changes; the default HTML, the preview and the
    HTML the final PDF is printed from carry none (extract.from_print_html reads every text node of the final HTML)."""
    s, p, base_dir = standard_bound
    client = s.get(Client, p.client_id)
    draft = engagement_binding.bind(s, p, bind_standard(s, p, docs.latest_proposal_draft(s, p.id), charts=True), charts=True)
    markdown = docs._render_markdown(p, client, [], None, draft, base_dir, visuals=None)
    charts = docs._draft_charts(draft)
    plain = docs._markdown_text_to_print_html(markdown, base_dir, "t", charts=charts)
    assert SENTINEL_PREFIX not in plain and SENTINEL_PREFIX not in docs.render_preview_html(s, p.id)
    assert docs._markdown_text_to_print_html(markdown, base_dir, "t", charts=charts, layout=LayoutOverrides()) == plain
    marked = docs._markdown_text_to_print_html(markdown, base_dir, "t", charts=charts, layout=LayoutOverrides(sentinels=True))
    assert SENTINEL_LINE.sub("", marked) == plain  # the sentinel lines are the only difference
    slugs = re.findall(rf"{SENTINEL_PREFIX}-([a-z0-9-]+)</div>", marked)
    mapping = docs._sentinel_map(markdown)
    assert sorted(slug for slug in slugs if "-fig" not in slug) == sorted(mapping)
    assert set(mapping.values()) >= {"Table of Contents", "Document Version History", GLANCE_HEADING, "Overview & Objectives",
                                     "Scope Limitations (Phase 1)", "Pricing", "Executive Summary", "Master Services Agreement"}
    assert mapping["overview-objectives"] == "Overview & Objectives" and mapping["scope-limitations-phase-1"] == "Scope Limitations (Phase 1)"
    assert docs._section_slug("Overview & Objectives") == "overview-objectives" and docs._section_slug(GLANCE_HEADING) == "engagement-at-a-glance"
    assert [slug for slug in slugs if "-fig" in slug] == ["engagement-at-a-glance-fig1", "pricing-fig1", "pricing-fig2"]
    assert marked.count('<figure class="chart"') == 3
    for match in SENTINEL_LINE.finditer(marked):  # every sentinel sits inside its section, before </section>
        close, following = marked.index("</section>", match.end()), marked.find("<section", match.end())
        assert following == -1 or close < following
    printed: list[str] = []

    def fake_print(html_path: Path, pdf_path: Path) -> None:
        printed.append(html_path.read_text(encoding="utf-8"))
        writer = PdfWriter()
        writer.add_blank_page(612, 792)
        with open(pdf_path, "wb") as handle:
            writer.write(handle)

    monkeypatch.setattr(docs, "_render_html_to_pdf", fake_print)
    docs.generate_pdf(s, p.id, force=True, output_dir=tmp_path / "pdf", persist=False)
    assert printed and SENTINEL_PREFIX not in printed[-1]


def test_figure_sentinel_is_the_last_child_of_its_figure() -> None:
    """A sentinel between a figure and the next block would stop the figure's bottom margin collapsing with that block's
    top margin, and the content below it would move (a pass-1 render of the standard_bound fixture grew from 8 to 9 pages).
    As the figure's last child it moves nothing; the sentinel line is still the only difference from the plain HTML."""
    image = ChartImage("timeline", "<svg></svg>", Path("timeline.png"), "Timeline", "Hours by phase.", "Hours by phase.")
    markdown = "# Test\n\n# Pricing\n\nIntro.\n\n<!-- chart:timeline -->\n\nAfter the figure.\n"
    charts = {"images": {"timeline": image}}
    plain = docs._parse_markdown(markdown, Path("."), charts=charts)
    marked = docs._parse_markdown(markdown, Path("."), charts=charts, layout=LayoutOverrides(sentinels=True))
    assert f"</figcaption>\n{sentinel_html('pricing-fig1')}</figure>\n<p>After the figure.</p>" in marked
    assert SENTINEL_LINE.sub("", marked) == plain


def _page_texts(pdf: Path) -> list[str]:
    """The text of every page that has any, sentinel text taken out. A page with no text of its own (a blank page, or an
    empty page a sentinel at the page bottom makes) is left out."""
    texts = (re.sub(r"\s+", " ", re.sub(rf"{SENTINEL_PREFIX}\S*", " ", page.extract_text() or "")).strip() for page in PdfReader(str(pdf)).pages)
    return [text for text in texts if text]


@needs_chromium
def test_real_render_with_sentinels_moves_no_content_and_finds_every_section_end(standard_bound, fake_render, pdf_dir) -> None:
    """The invariant the layout loop stands on, through the production printer: every page of the pass-1 render carries
    the text it carries in the plain render (a sentinel moves no content across a page break; the one thing it can add is
    an empty page, see measure_pdf), and measure_pdf finds the end of every section in the map, in document order, Pricing
    included (its last callout ends at the page bottom, where a sentinel is clamped to the edge)."""
    s, p, base_dir = standard_bound
    client = s.get(Client, p.client_id)
    draft = engagement_binding.bind(s, p, bind_standard(s, p, docs.latest_proposal_draft(s, p.id), charts=True), charts=True)
    markdown = docs._render_markdown(p, client, [], None, draft, base_dir, visuals=None)
    options = dict(charts=docs._draft_charts(draft), header=docs._print_header(p, client), tiles=docs._print_tiles(p, client, draft))
    for name, layout in (("plain", None), ("marked", LayoutOverrides(sentinels=True))):
        (pdf_dir / f"{name}.html").write_text(docs._markdown_text_to_print_html(markdown, base_dir, "t", layout=layout, **options), encoding="utf-8")
        docs._render_html_to_pdf(pdf_dir / f"{name}.html", pdf_dir / f"{name}.pdf")
    assert len(_page_texts(pdf_dir / "plain.pdf")) > 4  # the text really was read
    assert _page_texts(pdf_dir / "marked.pdf") == _page_texts(pdf_dir / "plain.pdf")
    mapping = docs._sentinel_map(markdown)
    measure = measure_pdf(pdf_dir / "marked.pdf", mapping)
    assert measure.page_count == len(PdfReader(str(pdf_dir / "marked.pdf")).pages)
    assert [e.heading for e in measure.sections] == list(mapping.values())  # all found, in document order
    assert measure.pages[0].sections == () and all(page.sections for page in measure.pages[1:measure.sections[-1].page])  # none on the cover, every page up to the last end in a section
