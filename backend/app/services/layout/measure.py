"""Page measurement for the layout pass: invisible sentinels in the pass-1 HTML, read back from the PDF with pypdf.

Imports stdlib and pypdf only, so document_service can import it without a cycle."""

import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

PAGE_BODY_TOP_IN = 0.75  # design_tokens.PAGE.top_in
PAGE_BODY_BOTTOM_IN = 10.15  # 11 in - design_tokens.PAGE.bottom_in
SENTINEL_PREFIX = "LAYOUTMARK"  # 1 pt white text, pass-1 HTML only; never in the final HTML
_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_PT_PER_IN = 72.0
_SAME_LINE_IN = 0.02  # ink this far below a section's sentinel belongs to the next section
# A sentinel after a block that ends at the page bottom is clamped to the bottom edge, its baseline 0.006 in below it
# (probed); the running footer sits 0.18 in below the band, so a hair of slack keeps that sentinel and nothing else.
_BOTTOM_SLACK_IN = 0.02
# Chromium leaves out a glyph that lies wholly below the page's content area, and a clamped sentinel's hyphens do: the
# text layer reads LAYOUTMARKpricing for LAYOUTMARK-pricing (probed: hyphens, dots, underscores and spaces vanish there,
# letters and digits, which rise above the baseline, stay). Slugs are matched without punctuation and spaces.
_NOT_ALNUM = re.compile(r"[\W_]+")


@dataclass(frozen=True)
class PageFill:
    page: int
    fill: float  # (lowest body ink - top) / (bottom - top), 0..1
    sections: tuple[str, ...]


@dataclass(frozen=True)
class SectionEnd:
    heading: str
    page: int
    y_in: float


@dataclass(frozen=True)
class LayoutMeasure:
    page_count: int
    pages: tuple[PageFill, ...]
    sections: tuple[SectionEnd, ...]
    dropped_pages: tuple[int, ...] = ()  # the physical PDF pages measure_pdf left out of the three fields above


def sentinel_html(slug: str) -> str:
    """The invisible div that marks the end of one section or figure: zero height, 1 pt white text, so it reaches the PDF
    text layer with its position. It belongs to the pass-1 HTML only; the final render carries none.

    It moves no content across pages, apart from the empty page it can add (measure_pdf drops that page). It does hold a
    line box, so it blocks the margin collapse of the block before it: in pass 1 a packed (compact) section sits up to
    about 0.11 in lower per packed boundary, and a page's fill reads up to about 0.05 high. That bias is accepted."""
    return ('<div class="layout-sentinel" aria-hidden="true" style="margin:0;padding:0;height:0;overflow:visible;'
            f'line-height:0;font-size:1pt;color:#fff">{SENTINEL_PREFIX}-{html.escape(slug)}</div>')


def y_from_top_in(page_height_pt: float, cm: Sequence[float], tm: Sequence[float]) -> float:
    """Inches below the page top of a text run's origin, from the matrices pypdf's text visitor hands over: the text
    matrix composed with the current transformation matrix (Chromium: cm = [0.75 0 0 -0.75 x0 y0], tm = [1 0 0 1 x y]),
    which gives the y in PDF user space (up from the page bottom), flipped here."""
    y_user = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
    return (page_height_pt - y_user) / _PT_PER_IN


def _body_runs(page) -> list[tuple[str, float]]:
    """(text, inches from the page top) of every text run inside the body band 0.75-10.15 in (plus the bottom slack), in
    stream order. A blank run is dropped, and so is a run with an identity text matrix (Chromium places the Teko headings
    and the right-aligned header box that way, and their position cannot be read from tm and cm); the running header and
    footer sit outside the band."""
    height = float(page.mediabox.height)
    runs: list[tuple[str, float]] = []

    def visit(text, cm, tm, font_dict, font_size) -> None:
        if not text.strip() or tuple(tm) == _IDENTITY:
            return
        y_in = y_from_top_in(height, cm, tm)
        if PAGE_BODY_TOP_IN <= y_in <= PAGE_BODY_BOTTOM_IN + _BOTTOM_SLACK_IN:
            runs.append((text.strip(), y_in))

    page.extract_text(visitor_text=visit)
    return runs


def measure_pdf(pdf_path: Path, sentinels: Mapping[str, str]) -> LayoutMeasure:
    """Each page's fill and the page -> section map of a PDF printed from the pass-1 HTML. sentinels maps a slug to its
    section heading: only a slug that is a key ends a section (the last such sentinel per heading wins); any other
    sentinel (a figure's `<key>-fig<k>`, or a section the caller left out of the map) is ink only, like body text.
    fill = (lowest body ink - 0.75) / 9.40, with sentinels counting as ink.

    The numbers describe the document as the final render (no sentinels) prints it. A section whose last block ends
    within its trailing margin of the page bottom (8 pt after a paragraph or a callout; the Executive Summary ends with a
    rule) has its sentinel clamped to the bottom edge, so its section end can read up to 10.17 in, and Chromium may add an
    empty page after it. A page with no body-band run at all (the running header and footer are outside the band and do
    not count) that directly follows a page whose last section end lies past 10.15 in is that page: it is left out, the
    later pages and section ends are numbered down by one, page_count does not count it, and dropped_pages lists the
    physical PDF page numbers left out (a caller that reads page numbers from the sentinel render's own text, such as the
    table-of-contents digits, corrects them by it).

    Pass 1 differs from the final layout in one more way: a section sentinel stops its section's last trailing margin
    collapsing into a packed (compact) next section, so the text after each packed boundary sits up to about 0.11 in lower
    and a page's fill reads up to about 0.05 high on a page with several packed boundaries. That bias is accepted, not
    corrected."""
    reader = PdfReader(str(pdf_path))
    physical_count = len(reader.pages)
    heading_of = {_NOT_ALNUM.sub("", slug): heading for slug, heading in sentinels.items()}
    with_body: set[int] = set()
    lowest_on: dict[int, float] = {}
    last_end: dict[str, SectionEnd] = {}
    for number, page in enumerate(reader.pages, start=1):
        for text, y_in in _body_runs(page):
            with_body.add(number)
            lowest_on[number] = max(lowest_on.get(number, PAGE_BODY_TOP_IN), y_in)
            heading = heading_of.get(_NOT_ALNUM.sub("", text[len(SENTINEL_PREFIX):])) if text.startswith(SENTINEL_PREFIX) else None
            if heading is not None and (heading not in last_end or (number, y_in) >= (last_end[heading].page, last_end[heading].y_in)):
                last_end[heading] = SectionEnd(heading, number, y_in)
    clamped_pages = {e.page for e in last_end.values() if e.y_in > PAGE_BODY_BOTTOM_IN}
    dropped = tuple(number for number in range(2, physical_count + 1) if number not in with_body and number - 1 in clamped_pages)
    renumbered = {old: new for new, old in enumerate((n for n in range(1, physical_count + 1) if n not in dropped), start=1)}
    page_count = len(renumbered)
    lowest = {renumbered[number]: y_in for number, y_in in lowest_on.items()}
    ends = sorted((SectionEnd(e.heading, renumbered[e.page], e.y_in) for e in last_end.values()), key=lambda e: (e.page, e.y_in))
    pages = []
    for number in range(1, page_count + 1):
        here = [e for e in ends if e.page == number]
        first = next((k for k, e in enumerate(ends) if e.page >= number), len(ends))  # here[0] when here is non-empty
        headings = [e.heading for e in here]
        if not here and 0 < first < len(ends):
            headings = [ends[first].heading]  # a section ended earlier and this one, still open, follows it
        elif here and first + len(here) < len(ends) and lowest.get(number, 0.0) > here[-1].y_in + _SAME_LINE_IN:
            headings.append(ends[first + len(here)].heading)  # ink below the page's last sentinel: the next section started here
        fill = (lowest.get(number, PAGE_BODY_TOP_IN) - PAGE_BODY_TOP_IN) / (PAGE_BODY_BOTTOM_IN - PAGE_BODY_TOP_IN)
        pages.append(PageFill(number, min(max(fill, 0.0), 1.0), tuple(headings)))
    return LayoutMeasure(page_count, tuple(pages), tuple(ends), dropped)
