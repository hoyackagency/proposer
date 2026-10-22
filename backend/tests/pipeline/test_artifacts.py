from io import BytesIO
import shutil
import subprocess
import tempfile
from pathlib import Path

from docx import Document
from docx.shared import Inches
from PIL import Image
import pytest

from tests.pipeline import artifacts as art
from tests.visual_fixtures import gradient_png

TOC_TEXT = """Table of Contents
Overview & Objectives
Pricing
Master Services Agreement
Overview & Objectives
body text
Pricing
more
Master Services Agreement
"""


def png(width: int, height: int) -> BytesIO:
    return BytesIO(gradient_png(width, height))


def test_toc_lists_every_later_heading() -> None:
    assert art.pdf_toc_matches_headings(TOC_TEXT, ["Overview & Objectives", "Pricing", "Master Services Agreement"]) == []
    assert art.pdf_toc_matches_headings(TOC_TEXT, ["Overview & Objectives", "Exhibit A"]) == ["Exhibit A"]


def test_toc_ignores_headings_found_only_in_the_body() -> None:
    text = TOC_TEXT + "Exhibit A\nappendix body\n"
    assert art.pdf_toc_matches_headings(text, ["Pricing", "Exhibit A"]) == ["Exhibit A"]


def test_toc_lines_with_page_numbers_and_dot_leaders() -> None:
    text = ("- page 2 of 9 -\nTable of Contents\nDocument Version History 2\nOverview & Objectives 3\nPricing ........ 6\n"
            "Master Services Agreement 8\nDocument Version History\nDate Version\nOverview & Objectives\nExhibit A\n")
    assert art.pdf_toc_matches_headings(text, ["Overview & Objectives", "Pricing", "Master Services Agreement"]) == []
    assert art.pdf_toc_matches_headings(text, ["Pricing", "Exhibit A"]) == ["Exhibit A"]


def jpeg(width: int, height: int) -> BytesIO:
    out = BytesIO()
    Image.open(png(width, height)).convert("RGB").save(out, format="JPEG")
    out.seek(0)
    return out


def test_docx_image_classification(tmp_path) -> None:
    doc = Document()
    doc.add_picture(png(1620, 456), width=Inches(5))   # logo
    doc.add_picture(png(1248, 520), width=Inches(5))   # chart
    doc.add_picture(jpeg(1680, 720), width=Inches(5))  # visual (a .print.jpg)
    doc.add_picture(jpeg(1680, 720), width=Inches(5))  # the same image in a second slot: one media file, two pictures
    path = tmp_path / "a.docx"
    doc.save(path)
    assert sorted(art.docx_images(path)) == [(1248, 520), (1620, 456)]
    assert art.docx_chart_count(path) == 1 and art.docx_visual_count(path) == 2


def test_markdown_figures_and_placeholders(tmp_path) -> None:
    md = tmp_path / "a.md"
    md.write_text("# T\n\n*Figure: Chance of finishing. Our offer.*\n\ntext {{client_name}} TBD\n", encoding="utf-8")
    assert art.markdown_figures(md) == ["*Figure: Chance of finishing. Our offer.*"]
    assert art.placeholders(md.read_text()) == ["{{client_name}}", "TBD"]
    assert art.placeholders("clean prose") == []


def test_internal_leaks_use_the_export_check_patterns() -> None:
    assert art.internal_leaks("Our gross margin is 42% on this work.")
    assert art.internal_leaks("The fee is $10,000.") == []


def test_msa_preamble_is_the_agreement_sentence() -> None:
    text = "intro\nThis Master Services Agreement (the “Agreement”) is by and between Hoyack LLC and Acme (“Client”). Next sentence.\n"
    assert art.msa_preamble(text).startswith("This Master Services Agreement") and art.msa_preamble(text).endswith("(“Client”).")


@pytest.mark.skipif(shutil.which("chromium") is None, reason="no chromium")
def test_pdf_helpers_on_a_real_render() -> None:
    # A snap Chromium cannot see the system /tmp, so render under the working directory.
    work = Path(tempfile.mkdtemp(dir=Path.cwd()))
    try:
        html = work / "a.print.html"
        html.write_text('<html><body><figure class="chart"><svg></svg></figure><h1>Hello</h1></body></html>', encoding="utf-8")
        pdf = work / "a.pdf"
        subprocess.run(["chromium", "--headless=new", "--no-sandbox", "--disable-gpu", f"--print-to-pdf={pdf}", html.as_uri()],
                       check=True, capture_output=True, timeout=60)
        assert art.pdf_pages(pdf) == 1 and "Hello" in art.pdf_text(pdf)
        assert art.print_html_chart_count(html.read_text(encoding="utf-8")) == 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_toc_lines_with_section_numbers() -> None:
    text = "Table of Contents\nDocument Version History 2\n1 Overview & Objectives 3\n2 Pricing 9\nMaster Services Agreement 12\n1 Overview & Objectives\n"
    assert art.pdf_toc_matches_headings(text, ["Overview & Objectives", "Pricing", "Master Services Agreement"]) == []
    assert art.pdf_toc_matches_headings(text, ["Pricing", "Exhibit A"]) == ["Exhibit A"]


def test_numbered_headings_in_the_pdf_text() -> None:
    toc = "Table of Contents\n1 Engagement at a Glance 3\n2 Overview & Objectives 4\n"
    assert art.pdf_has_numbered_headings(toc + "page\n1Engagement at a Glance\nbody")  # the text layer fused the span
    assert art.pdf_has_numbered_headings(toc + "x\n  1  Engagement at a Glance\n")
    assert not art.pdf_has_numbered_headings(toc + "page\nEngagement at a Glance\nbody")  # only the TOC is numbered
    assert not art.pdf_has_numbered_headings("Engagement at a Glance\nOverview & Objectives\n")
    assert not art.pdf_has_numbered_headings("costs 1 Overview\ncosts 1 Overview")  # not at a line start
    assert not art.pdf_has_numbered_headings("\n11 Overview\n11 Overview")


def test_first_figure_is_numbered_when_a_chart_printed() -> None:
    assert art.pdf_first_figure_ok("Figure 1.1 — Each step is an invoice", 1)
    assert not art.pdf_first_figure_ok("Each step is an invoice", 3)
    assert art.pdf_first_figure_ok("no charts here", 0)
