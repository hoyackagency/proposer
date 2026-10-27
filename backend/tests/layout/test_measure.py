"""Page measurement for the layout pass: invisible sentinels in the pass-1 HTML, read back with pypdf."""

import bisect
import html as html_mod
import itertools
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
from app.services.layout.measure import _body_runs  # the runs measure_pdf reads, for comparing two renders' text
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
    """A zero-height in-flow wrapper (position: relative; height 0) holding an absolutely positioned span of 1 pt white text,
    in the pass-1 HTML only: the span reaches the PDF text layer with its position and names its slug after the prefix. The
    wrapper has no line box and nothing in flow, so the margins around it collapse through it as if it were not there."""
    assert SENTINEL_PREFIX == "LAYOUTMARK"
    assert sentinel_html("overview-objectives") == (
        '<div class="layout-sentinel" aria-hidden="true" style="position:relative;margin:0;padding:0;height:0">'
        '<span style="position:absolute;left:0;top:0;font-size:1pt;line-height:0;color:#fff">LAYOUTMARK-overview-objectives</span></div>')
    assert "LAYOUTMARK-a&amp;b" in sentinel_html("a&b")
    assert "\n" not in sentinel_html("a")  # one line: the tests strip a sentinel as a line
    assert PAGE_BODY_TOP_IN == dt.PAGE.top_in == 0.75
    assert PAGE_BODY_BOTTOM_IN == pytest.approx(11 - dt.PAGE.bottom_in) == 10.15
    assert PageFill(1, 0.5, ("Pricing",)).sections == ("Pricing",) and SectionEnd("Pricing", 1, 2.0).y_in == 2.0
    assert LayoutMeasure(1, (PageFill(1, 0.0, ()),), ()).page_count == 1
    assert LayoutMeasure(1, (PageFill(1, 0.0, ()),), ()).dropped_pages == ()  # additive: the three-argument form stays valid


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


def test_measure_drops_the_empty_page_that_follows_a_clamped_section_end(tmp_path) -> None:
    """Chromium can add an empty page after a section sentinel it clamped to the page bottom, and the final render has
    none. The measure leaves that page out, numbers the later pages and section ends down by one, does not count it, and
    names the physical page it dropped. The page with only the running header and footer has no body-band run."""
    pdf = _fake_pdf(tmp_path / "phantom.pdf", [
        [("Body text", 2.0), ("LAYOUTMARK-overview-objectives", 5.5)],
        [("Issues body", 3.0), ("LAYOUTMARKissuesyouface", 10.156)],
        [("Confidential · Prepared for X", 0.57), ("Page 3 of 4", 10.33)],
        [("Solutions body", 1.5), ("LAYOUTMARK-solutions-that-define-success", 4.0)],
    ])
    measure = measure_pdf(pdf, SENTINELS)
    assert measure.page_count == 3 and measure.dropped_pages == (3,)
    assert [p.page for p in measure.pages] == [1, 2, 3]
    assert [(e.heading, e.page) for e in measure.sections] == [("Overview & Objectives", 1), ("Issues You Face", 2),
                                                               ("Solutions That Define Success", 3)]
    assert [p.sections for p in measure.pages] == [("Overview & Objectives",), ("Issues You Face",), ("Solutions That Define Success",)]
    assert [p.fill for p in measure.pages] == pytest.approx([(5.5 - 0.75) / BODY_IN, 1.0, (4.0 - 0.75) / BODY_IN], abs=1e-3)
    two = _fake_pdf(tmp_path / "two.pdf", [  # two such pages: each later page and end moves down by the number dropped before it
        [("A", 2.0), ("LAYOUTMARK-overview-objectives", 10.156)], [("Confidential", 0.57)],
        [("B", 2.0), ("LAYOUTMARK-issues-you-face", 10.156)], [("Confidential", 0.57)],
        [("C", 2.0), ("LAYOUTMARK-solutions-that-define-success", 4.0)],
    ])
    measure = measure_pdf(two, SENTINELS)
    assert measure.page_count == 3 and measure.dropped_pages == (2, 4)
    assert [(e.heading, e.page) for e in measure.sections] == [("Overview & Objectives", 1), ("Issues You Face", 2),
                                                               ("Solutions That Define Success", 3)]


def test_measure_keeps_an_empty_page_that_no_clamped_section_end_precedes(tmp_path) -> None:
    """Only the page right after a section end past the band bottom is the page a sentinel adds: after an end inside the
    band, or after a clamped sentinel that is only ink (a figure's), an empty page stays and counts."""
    inside = _fake_pdf(tmp_path / "inside.pdf", [
        [("Body", 2.0), ("LAYOUTMARK-overview-objectives", 10.14)],
        [("Confidential · Prepared for X", 0.57), ("Page 2 of 3", 10.33)],
        [("LAYOUTMARK-issues-you-face", 2.0)],
    ])
    measure = measure_pdf(inside, SENTINELS)
    assert measure.page_count == 3 and measure.dropped_pages == ()
    assert measure.pages[1] == PageFill(2, 0.0, ("Issues You Face",))
    ink = _fake_pdf(tmp_path / "ink.pdf", [[("Body", 2.0), ("LAYOUTMARKoverviewobjectivesfig1", 10.156)], [("Page 2 of 2", 10.33)]])
    measure = measure_pdf(ink, SENTINELS)
    assert measure.page_count == 2 and measure.dropped_pages == () and measure.sections == ()


def test_page_texts_leaves_out_a_sentinel_whichever_way_it_prints(tmp_path) -> None:
    """A clamped sentinel loses its hyphens in the text layer: one Chromium and pypdf print LAYOUTMARKpricing, the gate's
    print "LAYOUTMARK pricing". However it prints, nothing of its slug may stay in the page text."""
    plain = _fake_pdf(tmp_path / "plain.pdf", [[("Body text", 2.0)]])
    for spelling in ("LAYOUTMARK-pricing", "LAYOUTMARKpricing", "LAYOUTMARK pricing"):
        marked = _fake_pdf(tmp_path / "marked.pdf", [[("Body text", 2.0), (spelling, 10.156)]])
        assert _page_texts(marked, ["pricing"]) == _page_texts(plain, ["pricing"]) == ["Bodytext"]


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


def _margins_html(mark) -> str:
    """Blocks with real margins: a sentinel between two of them, one ending a section that a packed section follows, and
    one ending the packed section."""
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
@page {{ size: Letter; margin: {dt.PAGE.top_in}in {dt.PAGE.side_in}in {dt.PAGE.bottom_in}in {dt.PAGE.side_in}in; }}
body {{ margin: 0; font: 10.5pt Arial; }}
p {{ margin: 0 0 8pt; }}
.section {{ break-before: page; }}
.section.compact {{ break-before: auto; margin-top: 0.16in; }}
</style></head><body>
<section class="section"><p>First block.</p>{mark("one")}<p>Second block.</p><p>Last block of the first section.</p>{mark("first")}</section>
<section class="section compact"><p>Packed section text.</p><p>More packed text.</p>{mark("packed")}</section>
</body></html>"""


@needs_chromium
def test_sentinels_do_not_move_the_blocks_around_them(pdf_dir) -> None:
    """The margins on either side of a sentinel collapse through it: every other run of a measuring render sits exactly
    where it does in the plain render, whether the sentinel is between two blocks or ends a section a packed one follows."""
    ink = {}
    for name, mark in (("plain", lambda slug: ""), ("marked", sentinel_html)):
        (pdf_dir / f"{name}.html").write_text(_margins_html(mark), encoding="utf-8")
        docs._render_html_to_pdf(pdf_dir / f"{name}.html", pdf_dir / f"{name}.pdf")
        ink[name] = [[(text, round(y, 3)) for text, y in _body_runs(page) if not text.startswith(SENTINEL_PREFIX)]
                     for page in PdfReader(str(pdf_dir / f"{name}.pdf")).pages]
    assert len(ink["plain"]) == 1 and len(ink["plain"][0]) == 5 and ink["marked"] == ink["plain"]


def _edge_html(mark, height_in: float) -> str:
    """A section whose one block, with its 8 pt bottom margin, ends within `height_in` of the page top, then a second section."""
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
@page {{ size: Letter; margin: {dt.PAGE.top_in}in {dt.PAGE.side_in}in {dt.PAGE.bottom_in}in {dt.PAGE.side_in}in; }}
body {{ margin: 0; font: 10.5pt Arial; }}
p {{ margin: 0 0 8pt; }}
.section {{ break-before: page; }}
</style></head><body>
<section class="section"><div style="height:{height_in}in;margin:0 0 8pt"></div>{mark("first")}</section>
<section class="section"><p>Next section.</p>{mark("next")}</section>
</body></html>"""


@needs_chromium
def test_a_section_end_at_the_page_bottom_keeps_the_plain_page_count(pdf_dir) -> None:
    """A section whose last block ends within its 8 pt margin of the page bottom has its mark clamped to the edge, and
    Chromium may add an empty page after it: however that goes, the measure of the marked render, after the fold, has the
    plain render's page count and puts each section's end on the page of the plain render that holds its last block."""
    for height in (9.20, 9.29, 9.33, 9.37, 9.40):
        pages = {}
        for name, mark in (("plain", lambda slug: ""), ("marked", sentinel_html)):
            (pdf_dir / f"{name}.html").write_text(_edge_html(mark, height), encoding="utf-8")
            docs._render_html_to_pdf(pdf_dir / f"{name}.html", pdf_dir / f"{name}.pdf")
            pages[name] = len(PdfReader(str(pdf_dir / f"{name}.pdf")).pages)
        measure = measure_pdf(pdf_dir / "marked.pdf", {"first": "First", "next": "Next"})
        assert measure.page_count == pages["plain"] == 2, (height, pages, measure.dropped_pages)
        assert pages["marked"] - len(measure.dropped_pages) == pages["plain"], (height, pages, measure.dropped_pages)
        assert [(e.heading, e.page) for e in measure.sections] == [("First", 1), ("Next", 2)], height


SENTINEL_LINE = re.compile(r'\n<div class="layout-sentinel"[^<]*><span[^<]*>[^<]*</span></div>')  # a sentinel on a line of its own


def sentinel_slugs(markup: str) -> list[str]:
    """The slugs of the sentinels in a measuring render's HTML, in document order."""
    return re.findall(rf"{SENTINEL_PREFIX}-([a-z0-9-]+)</span>", markup)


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
    slugs = sentinel_slugs(marked)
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
    """A figure is kept whole across a page break, so its sentinel goes inside it, after the caption, and the mark and the
    figure it ends never part (the earlier line-box sentinel also stopped the figure's bottom margin collapsing with the next
    block's top margin when it stood between them, and a pass-1 render of the standard_bound fixture grew from 8 to 9 pages).
    The sentinel line is the only difference from the plain HTML."""
    image = ChartImage("timeline", "<svg></svg>", Path("timeline.png"), "Timeline", "Hours by phase.", "Hours by phase.")
    markdown = "# Test\n\n# Pricing\n\nIntro.\n\n<!-- chart:timeline -->\n\nAfter the figure.\n"
    charts = {"images": {"timeline": image}}
    plain = docs._parse_markdown(markdown, Path("."), charts=charts)
    marked = docs._parse_markdown(markdown, Path("."), charts=charts, layout=LayoutOverrides(sentinels=True))
    assert f"</figcaption>\n{sentinel_html('pricing-fig1')}</figure>\n<p>After the figure.</p>" in marked
    assert SENTINEL_LINE.sub("", marked) == plain


def test_section_sentinel_comes_after_the_closed_keep_wrappers() -> None:
    """The sentinel ends its <section> after any keep wrapper that is still open when the section closes (the glance
    tail's unit, a heading whose first block has not come), never inside it: inside, it would sit in the unbreakable unit
    and the wrapper would close after the section's end."""
    layout = LayoutOverrides(sentinels=True)
    glance = "# Test\n\n# Engagement at a Glance\n\nSummary.\n\n**Assumptions**\n\n- Kickoff is confirmed.\n\n# Overview & Objectives\n\nText.\n"
    assert f"</ul>\n</div>\n{sentinel_html('engagement-at-a-glance')}\n</section>" in docs._parse_markdown(glance, Path("."), layout=layout)
    bare = "# Test\n\n# Pricing\n\n# Executive Summary\n\nText.\n"
    assert f"</h1>\n</div>\n{sentinel_html('pricing')}\n</section>" in docs._parse_markdown(bare, Path("."), layout=layout)


def test_figure_outside_a_section_gets_no_sentinel() -> None:
    """A chart marker that comes before any section opens ends up in the cover, which is never measured: a figure sentinel
    is numbered within its section, so it gets none."""
    image = ChartImage("timeline", "<svg></svg>", Path("timeline.png"), "Timeline", "Hours by phase.", "Hours by phase.")
    markdown = "<!-- chart:timeline -->\n\n# Test\n\n# Pricing\n\nIntro.\n"
    marked = docs._parse_markdown(markdown, Path("."), charts={"images": {"timeline": image}}, layout=LayoutOverrides(sentinels=True))
    cover = marked[:marked.index("</section>")]
    assert '<figure class="chart">' in cover and SENTINEL_PREFIX not in cover
    assert sentinel_html("pricing") in marked  # the Pricing section still ends with its own


def _page_texts(pdf: Path, slugs: list[str]) -> list[str]:
    """The body text of every page, one string per page (letters and digits only), with the sentinels taken out by their
    slugs: a clamped sentinel prints as LAYOUTMARKpricing on one Chromium and pypdf and as "LAYOUTMARK pricing" on another.
    Only the body band counts: the running header and footer, "Page N of M" included, are outside it, so a page the
    render adds or drops changes the length of the list and no other page's text."""
    squashed = [re.sub(r"[\W_]+", "", SENTINEL_PREFIX + slug) for slug in slugs]
    sentinel = re.compile("|".join(sorted(map(re.escape, squashed), key=len, reverse=True)))  # the longer slug first
    return [sentinel.sub("", "".join(re.sub(r"[\W_]+", "", text) for text, _ in _body_runs(page))) for page in PdfReader(str(pdf)).pages]


_NOT_TEXT = re.compile(r"<(style|script|title|desc)\b.*?</\1>", re.S)
_TAG = re.compile(r"<[^>]+>")
_RUNNING_LINE = re.compile(r"Confidential · Prepared for|^Page \d+ of \d+|Hoyack, LLC · Confidential")


def _alnum(value: str) -> str:
    return re.sub(r"[\W_]+", "", value.replace("\ufb01", "fi").replace("\ufb02", "fl"))


def plain_section_pages(plain_html: str, plain_pdf: Path, tail: int = 24) -> dict[str, int]:
    """heading -> the page of the plain (sentinel-free) render that holds the section's last line, found without sentinels:
    the last `tail` letters and digits of the section's text, from its HTML, searched for in the PDF's text (the running
    header and footer lines left out, pages joined so a line can straddle a break) from where the section before it ended.
    A closing rule (the Executive Summary ends with one) is the section's last line, and it can spill alone onto the page
    after the text: a section whose HTML ends with <hr> and whose next page has no text of its own ends on that page."""
    texts = []
    for page in PdfReader(str(plain_pdf)).pages:
        lines = (page.extract_text() or "").replace("\ufb01", "fi").replace("\ufb02", "fl").splitlines()
        texts.append(_alnum("".join(line for line in lines if not _RUNNING_LINE.search(line))))
    flat, ends = "".join(texts), list(itertools.accumulate(len(text) for text in texts))
    found: dict[str, int] = {}
    cursor = 0
    for attrs, body in re.findall(r"<section\b([^>]*)>(.*?)</section>", plain_html, re.S):
        if 'class="cover"' in attrs:
            continue  # the cover is never measured
        heading = html_mod.unescape(_TAG.sub("", re.sub(r'<span class="num">.*?</span>', "", re.search(r"<h1[^>]*>(.*?)</h1>", body, re.S).group(1))))
        last = _alnum(html_mod.unescape(_TAG.sub(" ", _NOT_TEXT.sub(" ", body))))[-tail:]
        at = flat.find(last, cursor)
        assert at >= 0, f"the end of {heading!r} is not in the plain render's text"
        page = 1 + bisect.bisect_right(ends, at + len(last) - 1)
        if re.search(r"<hr\s*/?>\s*$", body) and page < len(texts) and not texts[page]:
            page += 1  # the closing rule spilled onto the text-less page that follows
        found[heading] = page
        cursor = at + len(last)
    return found


@needs_chromium
def test_real_render_with_sentinels_moves_no_text_across_pages_and_finds_every_section_end(standard_bound, fake_render, pdf_dir) -> None:
    """The invariants the layout loop stands on, through the production printer: no page of the pass-1 render carries other
    body text than the same page of the plain render (a sentinel moves no text across a page break), the measure counts the
    pages the plain render has, and it finds the end of every section in the map, in document order, on the page of the plain
    render that holds the section's last line, Pricing included (its last callout ends at the page bottom)."""
    s, p, base_dir = standard_bound
    client = s.get(Client, p.client_id)
    draft = engagement_binding.bind(s, p, bind_standard(s, p, docs.latest_proposal_draft(s, p.id), charts=True), charts=True)
    markdown = docs._render_markdown(p, client, [], None, draft, base_dir, visuals=None)
    options = dict(charts=docs._draft_charts(draft), header=docs._print_header(p, client), tiles=docs._print_tiles(p, client, draft))
    html = {}
    for name, layout in (("plain", None), ("marked", LayoutOverrides(sentinels=True))):
        html[name] = docs._markdown_text_to_print_html(markdown, base_dir, "t", layout=layout, **options)
        (pdf_dir / f"{name}.html").write_text(html[name], encoding="utf-8")
        docs._render_html_to_pdf(pdf_dir / f"{name}.html", pdf_dir / f"{name}.pdf")
    slugs = sorted(set(sentinel_slugs(html["marked"])))
    plain_texts = _page_texts(pdf_dir / "plain.pdf", slugs)
    assert sum(1 for text in plain_texts if text) > 4  # the text really was read
    mapping = docs._sentinel_map(markdown)
    measure = measure_pdf(pdf_dir / "marked.pdf", mapping)
    marked_texts = [text for number, text in enumerate(_page_texts(pdf_dir / "marked.pdf", slugs), start=1) if number not in measure.dropped_pages]
    assert marked_texts == plain_texts
    assert measure.page_count == len(plain_texts) == len(measure.pages)  # the pages of the document as it prints
    assert [e.heading for e in measure.sections] == list(mapping.values())  # all found, in document order
    assert {e.heading: e.page for e in measure.sections} == plain_section_pages(html["plain"], pdf_dir / "plain.pdf")  # on the right pages
    assert measure.pages[0].sections == () and all(page.sections for page in measure.pages[1:measure.sections[-1].page])  # none on the cover, every page up to the last end in a section
