"""§3.12 OI-ALT: every chart SVG carries role="img" and an aria-label, so Chromium's tagged PDF gives its /Figure an /Alt."""

import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

import app.services.document_service as docs
from app.services.charts import render

needs_chromium = pytest.mark.skipif(render.find_chromium() is None, reason="no Chromium")
ALT = "3 invoices totalling $36,750, the first of $7,350 and the last of $6,588.75."


def test_with_alt_marks_the_svg_root_once() -> None:
    svg = '<svg xmlns="http://www.w3.org/2000/svg" class="hoyack-chart"><title>t</title></svg>'
    out = render._with_alt(svg, 'Fees & "terms" <2026>')
    assert out.startswith('<svg role="img" aria-label="Fees &amp; &quot;terms&quot; &lt;2026&gt;" xmlns=')
    assert out.count("aria-label") == 1 and out.endswith("</svg>")


@pytest.mark.parametrize("alt", [ALT, ""])
def test_render_chart_and_print_html_carry_the_alt(tmp_path, alt) -> None:
    """A cache hit (no Chromium): the ChartImage's svg is marked at read time, so the figure HTML every chart prints through
    carries it; the cover picture stays decorative (alt="")."""
    spec = {"kind": "pricing_bar", "title": "Build is 54% of the $120,000 investment", "caption": "c", "alt": alt, "width": 624, "height": 150}
    key = render._key(render._prepare(spec))
    (tmp_path / f"{key}.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><title>t</title></svg>', encoding="utf-8")
    (tmp_path / f"{key}.png").write_bytes(b"png")
    image = render.render_chart(spec, cache_dir=tmp_path)
    expected = alt or spec["title"]
    assert image.svg.startswith(f'<svg role="img" aria-label="{expected}" xmlns=')
    assert f'aria-label="{expected}"' in docs._chart_figure_html(image, "1.1")
    assert 'aria-label' not in (tmp_path / f"{key}.svg").read_text(encoding="utf-8")
    assert docs._visual_html(SimpleNamespace(print_path=tmp_path / "cover.png"), tmp_path).endswith('alt="">')


def _figure_alts(reader: PdfReader) -> list[str]:
    alts: list[str] = []

    def walk(node) -> None:
        node = node.get_object()
        if not isinstance(node, dict):
            return
        if node.get("/S") == "/Figure" and node.get("/Alt"):
            alts.append(str(node["/Alt"]))
        kids = node.get("/K")
        for kid in kids if isinstance(kids, list) else [kids] if kids is not None else []:
            try:
                walk(kid)
            except Exception:   # marked-content ids are ints, not dictionaries
                continue

    walk(reader.trailer["/Root"]["/StructTreeRoot"])
    return alts


@needs_chromium
def test_pdf_struct_tree_has_a_figure_with_the_chart_alt() -> None:
    """Probed on Chromium 155: print-to-pdf is tagged by default and maps role="img" + aria-label to /Figure /Alt."""
    directory = Path(tempfile.mkdtemp(prefix="alt-pdf-", dir=Path(__file__).resolve().parent))   # snap Chromium cannot read /tmp
    try:
        svg = render._with_alt('<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100"><rect width="100" height="50"/></svg>', ALT)
        html_path, pdf_path = directory / "alt.html", directory / "alt.pdf"
        html_path.write_text(f"<!doctype html><html><body><p>Pricing</p>{docs._figure_html(svg, 'Each bar is one invoice.', '1.1')}"
                             "</body></html>", encoding="utf-8")
        docs._render_html_to_pdf(html_path, pdf_path)
        assert ALT in _figure_alts(PdfReader(pdf_path))
    finally:
        shutil.rmtree(directory, ignore_errors=True)
