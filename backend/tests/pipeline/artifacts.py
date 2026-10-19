"""Pure assertions over exported DOCX, PDF and Markdown files. No app state; safe to unit-test on tiny fixtures."""

from __future__ import annotations

from pathlib import Path
import re
import struct
import zipfile

from pypdf import PdfReader

from app.services.export_check.checks import INTERNAL_RES

LOGO_WIDTH, CHART_WIDTH = 1620, 1248
PLACEHOLDER_RE = re.compile(r"\{\{[^}]*\}\}|\[\[[^\]]*\]\]|\bTBD\b|\bTODO\b|\bXXX\b|<insert[^>]*>|\[input needed:[^\]]*\]|\blorem ipsum\b", re.IGNORECASE)
FIGURE_RE = re.compile(r"^\*Figure: .*\*$")


def pdf_pages(path: Path) -> int:
    return len(PdfReader(str(path)).pages)


def pdf_text(path: Path) -> str:
    return "\n".join((page.extract_text() or "") for page in PdfReader(str(path)).pages)


def pdf_toc_matches_headings(text: str, headings: list[str]) -> list[str]:
    """Headings missing from the TOC region: from 'Table of Contents' to the first later line that repeats a TOC line."""
    start = text.find("Table of Contents")
    if start < 0:
        return list(headings)
    lines = [line.strip() for line in text[start:].splitlines()][1:]
    toc: list[str] = []
    for line in lines:
        if line and line in toc:
            break
        toc.append(line)
    return [h for h in headings if h not in toc]


def print_html_chart_count(pdf_path: Path) -> int:
    html = pdf_path.with_name(pdf_path.name[: -len(".pdf")] + ".print.html")
    return html.read_text(encoding="utf-8").count('<figure class="chart"') if html.exists() else 0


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
    return sum(1 for w, _ in docx_images(path) if w not in (CHART_WIDTH, LOGO_WIDTH))


def markdown_figures(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if FIGURE_RE.match(line.strip())]


def placeholders(text: str) -> list[str]:
    return PLACEHOLDER_RE.findall(text)


def internal_leaks(text: str) -> list[str]:
    return [m.group(0) for pattern in INTERNAL_RES for m in pattern.finditer(text)]


def msa_preamble(text: str) -> str:
    match = re.search(r"This Master Services Agreement.*?\(“Client”\)\.", text, re.DOTALL)
    return re.sub(r"\s+", " ", match.group(0)) if match else ""
