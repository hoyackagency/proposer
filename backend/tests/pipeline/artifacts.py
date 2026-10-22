"""Pure assertions over exported DOCX, PDF and Markdown files. No app state; safe to unit-test on tiny fixtures."""

from __future__ import annotations

from pathlib import Path
import re
import struct
import zipfile

from pypdf import PdfReader

from app.services.export_check.checks import INTERNAL_RES

CHART_WIDTH = 1248
PLACEHOLDER_RE = re.compile(r"\{\{[^}]*\}\}|\[\[[^\]]*\]\]|\bTBD\b|\bTODO\b|\bXXX\b|<insert[^>]*>|\[input needed:[^\]]*\]|\blorem ipsum\b", re.IGNORECASE)
FIGURE_RE = re.compile(r"^\*Figure: .*\*$")


def pdf_pages(path: Path) -> int:
    return len(PdfReader(str(path)).pages)


def pdf_text(path: Path) -> str:
    return "\n".join((page.extract_text() or "") for page in PdfReader(str(path)).pages)


TOC_PAGE_RE = re.compile(r"[\s.\u2026]*\d+$")
TOC_NUMBER_RE = re.compile(r"^\d+\s+")  # the rendered section number (WS13): "6  Pricing"


def _toc_entry(line: str) -> str:
    """A TOC line without its section number, dot leader and page number ("6 Pricing ..... 9" -> "Pricing")."""
    return TOC_NUMBER_RE.sub("", TOC_PAGE_RE.sub("", line.strip()).strip())


def pdf_toc_matches_headings(text: str, headings: list[str]) -> list[str]:
    """Headings missing from the TOC region: from 'Table of Contents' to the first later line that repeats a TOC entry.

    Real PDF TOC lines carry page numbers (and may carry dot leaders), so entries are compared without them and a
    heading is listed when some entry starts with it.
    """
    start = text.find("Table of Contents")
    if start < 0:
        return list(headings)
    lines = [line.strip() for line in text[start:].splitlines()][1:]
    toc: list[str] = []
    for line in lines:
        entry = _toc_entry(line)
        if entry and entry in toc:
            break
        toc.append(entry)
    return [h for h in headings if not any(entry.startswith(h) for entry in toc if entry)]


# WS13: the first body section prints as "1 Engagement at a Glance" (or "1 Overview & Objectives" without a glance page).
# The number is its own span, so the PDF text layer may fuse it with the heading ("1Overview"): hence \s*.
NUMBERED_FIRST_HEADING_RE = re.compile(r"\n\s*1\s*(Engagement at a Glance|Overview)")


def pdf_has_numbered_headings(text: str) -> bool:
    """The PDF text layer carries the section numbers on the body heading, not only in the TOC: section 1 starts a line
    numbered at least twice (its TOC row and its heading)."""
    return len(NUMBERED_FIRST_HEADING_RE.findall(text)) >= 2


def pdf_first_figure_ok(text: str, chart_count: int) -> bool:
    """When a chart printed, the first figure of section 1 is numbered "Figure 1.1"; with no chart there is nothing to check."""
    return chart_count == 0 or "Figure 1.1" in text


def print_html_chart_count(html: str) -> int:
    return html.count('<figure class="chart"')


def docx_images(path: Path) -> list[tuple[int, int]]:
    sizes = []
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if name.startswith("word/media/") and name.endswith(".png"):
                head = z.read(name)[:24]
                sizes.append(struct.unpack(">II", head[16:24]))
    return sizes


def docx_chart_count(path: Path) -> int:
    return sum(1 for w, _ in docx_images(path) if w == CHART_WIDTH)


def docx_visual_count(path: Path) -> int:
    """Inline pictures that show a generated visual: references to JPEG media (a visual's print file is a .print.jpg;
    the logo and the charts are PNG). Pictures are counted, not media files, because Word stores identical images once."""
    with zipfile.ZipFile(path) as z:
        rels = dict(re.findall(r'Id="([^"]+)"[^>]*?Target="([^"]+)"', z.read("word/_rels/document.xml.rels").decode()))
        embeds = re.findall(r'<a:blip [^>]*?r:embed="([^"]+)"', z.read("word/document.xml").decode())
    return sum(1 for rid in embeds if rels.get(rid, "").lower().endswith((".jpg", ".jpeg")))


def markdown_figures(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if FIGURE_RE.match(line.strip())]


def placeholders(text: str) -> list[str]:
    return PLACEHOLDER_RE.findall(text)


def internal_leaks(text: str) -> list[str]:
    return [m.group(0) for pattern in INTERNAL_RES for m in pattern.finditer(text)]


def msa_preamble(text: str) -> str:
    match = re.search(r"This Master Services Agreement.*?\(“Client”\)\.", text, re.DOTALL)
    return re.sub(r"\s+", " ", match.group(0)) if match else ""
