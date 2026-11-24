"""The PDF cover always fits on page 1. The length ladder (title-long, title-xlong) was calibrated on covers without art;
a real proposal with cover art, a client logo, an "Attention:" line for the client's contact and a 53-character title
still pushed the cover foot alone onto page 2 (first without the Attention line at the 0.3in foot margin, then again
with it at 0.08in). The fix measures: after a render, a cover whose foot is not on page 1 is printed again with the
title one rung smaller.

These tests print real covers with Chromium: synthetic cover art at the printed 3:1 crop (1950x650, the cover slot's
final ratio), a synthetic client logo at the real one's proportions, and the non-Upwork prepared-by block."""

import base64
import io
import re
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader

import app.services.design_tokens as dt
import app.services.document_service as docs
from app.services.charts import render as chart_render

pytestmark = pytest.mark.skipif(chart_render.find_chromium() is None, reason="no Chromium")

TITLES = {
    "short": "Probate Discovery for Real Estate Investment",
    "53": "Ledger Developer II — Six-Month Contractor Proposal X",  # 53 characters, like the real one
    "74": "NetSuite Engineering and Customization Standards for Town &amp; Country Co.",
    "105": "A Multi-Phase Modernization Program for Finance, Operations, Supply Chain and Reporting Across Every Region",
}
CLIENT = "Example Client"
FOOT = f"Confidential · Prepared for {CLIENT}"


def _image(size: tuple[int, int], color: tuple[int, int, int], fmt: str = "JPEG") -> str:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, fmt)
    mime = "jpeg" if fmt == "JPEG" else "png"
    return f"data:image/{mime};base64,{base64.b64encode(buffer.getvalue()).decode()}"


ART = _image((1950, 650), (90, 120, 150))
CLIENT_LOGO = _image((1500, 1089), (200, 60, 60))
LOGO = _image((1620, 456), (255, 255, 255), "PNG")


def _cover(title: str, *, art: bool, client_logo: bool, attention: bool = False) -> str:
    parts = [f'<img class="logo" src="{LOGO}" alt="Hoyack">']
    if art:
        parts.append(f'<img class="cover-art" src="{ART}" alt="">')
    parts += [f'<h1 class="proposal-title">{title}</h1>', "<p>Proposal For:</p>"]
    if client_logo:
        parts.append(f'<img class="client-logo" src="{CLIENT_LOGO}" alt="Client Logo">')
    parts.append(f'<p class="brand-line">{CLIENT}</p>')
    if attention:  # the line _render_markdown adds when the client has a contact name
        parts.append('<p class="cover-contact">Attention: Robin Recipient</p>')
    parts += ['<p class="cover-prepared"><strong>Prepared by: Pat Example</strong></p>',
              '<p class="cover-contact">Hoyack, LLC</p>', '<p class="cover-contact">118 Broadway</p>',
              '<p class="cover-contact">Suite 221</p>', '<p class="cover-contact">San Antonio, Texas 78205</p>',
              '<p class="cover-url"><a href="http://www.hoyack.com/">www.hoyack.com</a></p>', "<p>Prepared November 17, 2026</p>"]
    return docs._cover_html(parts, "1.1")


def _document(title: str, *, art: bool, client_logo: bool, attention: bool = False) -> str:
    css = dt.print_css(preview=False, charts=False, visuals=art, header_left="Proposal", header_right=CLIENT,
                       footer_left=docs.footer_left(), fonts=dt.font_face_css("data"))
    rows = "".join(f"<tr><td>{n}  Section {n}</td><td>{n + 3}</td></tr>" for n in range(1, 9))
    body = "".join(f"<section><h1>Section {n}</h1>" + "<p>Body text for the section. " * 40 + "</p></section>" for n in range(1, 4))
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>t</title><style>{css}</style></head><body>'
            f"{_cover(title, art=art, client_logo=client_logo, attention=attention)}"
            f'<section class="toc"><h1>Table of Contents</h1><table class="toc-table">{rows}</table></section>'
            f"{body}</body></html>")


def _pages(pdf: Path) -> list[str]:
    return [_squash(docs._normalize_pdf_text(page.extract_text() or "")) for page in PdfReader(str(pdf)).pages]


def _body(page: str) -> str:
    """A page's text without its running header and footer."""
    return re.sub(r"^ProposalExampleClientPage\d+of\d+Hoyack,LLC·Confidential", "", page)


def _squash(text: str) -> str:
    return "".join(text.split())


COMBOS = [(t, art, logo, attention) for t in TITLES for art in (False, True) for logo in (False, True)
          for attention in (False, True)]


@pytest.mark.parametrize(("length", "art", "client_logo", "attention"), COMBOS)
def test_every_cover_fits_on_page_one(tmp_path: Path, length: str, art: bool, client_logo: bool, attention: bool) -> None:
    html_path, pdf = tmp_path / "doc.print.html", tmp_path / "doc.pdf"
    fit = docs.CoverFit()
    fit.render(_document(TITLES[length], art=art, client_logo=client_logo, attention=attention), html_path, pdf)
    pages = _pages(pdf)
    assert _squash(FOOT) in pages[0], f"cover foot spilled off page 1 at {fit.size!r}"
    assert _body(pages[1]).startswith(_squash("Table of Contents")), "page 2 does not start the front matter"
    assert _squash(FOOT) not in pages[1]
    assert not fit.overflow


def test_regression_art_logo_attention_line_and_a_53_character_title(tmp_path: Path) -> None:
    """The real failure: at the length ladder's 28pt the foot lands alone on page 2; the fit pass steps it down."""
    document = _document(TITLES["53"], art=True, client_logo=True, attention=True)
    assert 'class="proposal-title title-long"' in document
    html_path, pdf = tmp_path / "doc.print.html", tmp_path / "doc.pdf"
    html_path.write_text(document, encoding="utf-8")
    docs._render_html_to_pdf(html_path, pdf)
    assert not docs._cover_fits(pdf, FOOT), "the fixture no longer reproduces the spill at 28pt"
    fit = docs.CoverFit()
    fit.render(document, html_path, pdf)
    assert fit.size not in ("", "title-long") and not fit.overflow
    assert f'class="proposal-title {fit.size}"' in html_path.read_text(encoding="utf-8")
    assert docs._cover_fits(pdf, FOOT)


@pytest.mark.parametrize(("length", "art", "client_logo", "size"), [
    ("74", False, False, "title-long"),   # two 28pt lines, as today
    ("74", False, True, "title-long"),
    ("short", True, False, ""),           # the full 40pt size with art
    ("105", False, False, "title-xlong"),
])
def test_covers_that_fit_today_print_exactly_as_today(tmp_path: Path, monkeypatch, length: str, art: bool,
                                                      client_logo: bool, size: str) -> None:
    calls: list[Path] = []
    real = docs._render_html_to_pdf
    monkeypatch.setattr(docs, "_render_html_to_pdf", lambda h, p: (calls.append(p), real(h, p)))
    document = _document(TITLES[length], art=art, client_logo=client_logo)
    html_path, pdf = tmp_path / "doc.print.html", tmp_path / "doc.pdf"
    fit = docs.CoverFit()
    fit.render(document, html_path, pdf)
    assert fit.size == size and len(calls) == 1
    assert html_path.read_text(encoding="utf-8") == document  # byte for byte the HTML the length ladder writes


def test_a_fitted_size_carries_to_the_next_render(tmp_path: Path, monkeypatch) -> None:
    document = _document(TITLES["53"], art=True, client_logo=True, attention=True)
    html_path, pdf = tmp_path / "doc.print.html", tmp_path / "doc.pdf"
    fit = docs.CoverFit()
    fit.render(document, html_path, pdf)
    settled = fit.size
    calls: list[Path] = []
    real = docs._render_html_to_pdf
    monkeypatch.setattr(docs, "_render_html_to_pdf", lambda h, p: (calls.append(p), real(h, p)))
    fit.render(document, html_path, pdf)
    assert fit.size == settled and len(calls) == 1


def test_a_cover_that_never_fits_keeps_the_smallest_size_and_says_so(tmp_path: Path, monkeypatch) -> None:
    calls: list[Path] = []
    real = docs._render_html_to_pdf
    monkeypatch.setattr(docs, "_render_html_to_pdf", lambda h, p: (calls.append(p), real(h, p)))
    document = _document("Unfittable " * 120, art=True, client_logo=True)
    html_path, pdf = tmp_path / "doc.print.html", tmp_path / "doc.pdf"
    fit = docs.CoverFit()
    fit.render(document, html_path, pdf)
    assert fit.overflow and fit.size == docs.COVER_TITLE_LADDER[-1]
    assert len(calls) == len(docs.COVER_TITLE_LADDER) - docs.COVER_TITLE_LADDER.index("title-xlong")
    assert fit.report() == {"cover_title": docs.COVER_TITLE_LADDER[-1], "cover_overflow": True}


def test_html_without_a_cover_renders_once(tmp_path: Path, monkeypatch) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(docs, "_render_html_to_pdf", lambda h, p: calls.append(p))
    fit = docs.CoverFit()
    fit.render("<!doctype html><html><body><p>No cover</p></body></html>", tmp_path / "a.html", tmp_path / "a.pdf")
    assert len(calls) == 1 and fit.size is None and not fit.overflow


def test_print_css_carries_every_ladder_rung() -> None:
    css = dt.print_css(preview=False, charts=False, visuals=True, header_left="", header_right="", footer_left="", fonts="")
    for size in docs.COVER_TITLE_LADDER[1:]:
        assert f".cover-band h1.{size}" in css


def test_a_page_without_a_text_layer_is_not_read_as_a_spill(tmp_path: Path) -> None:
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    pdf = tmp_path / "blank.pdf"
    with open(pdf, "wb") as handle:
        writer.write(handle)
    assert docs._cover_fits(pdf, FOOT)
