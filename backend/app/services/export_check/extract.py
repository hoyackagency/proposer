# backend/app/services/export_check/extract.py
"""Turn a shipped artefact (markdown file, Word file, print HTML) into checkable sections."""

import re
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path

from app.services.export_check.model import ExportText, Section

MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
DOCX_HEADING_RE = re.compile(r"^(?:Heading (\d)|Section Heading)$")
# Chart markup (WS4) is figure furniture, not authored prose: its labels (prices, dates, percentages) must not reach the checks.
CHART_MARKER_LINE_RE = re.compile(r"^\s*<!--\s*chart:[a-z_]+\s*-->\s*$")
CHART_IMAGE_LINE_RE = re.compile(r"^\s*!\[[^\]]*\]\(charts/[^)]*\)\s*$")
CHART_FIGURE_LINE_RE = re.compile(r"^\s*\*Figure:.*\*\s*$")  # the markdown export's text stand-in for a chart


DOCX_SECTION_NUMBER_RE = re.compile(r"^\d+\t")  # the number and tab a "Section Heading" paragraph carries; "Heading N" keeps its own (MSA articles)


def _clean_heading(value: str) -> str:
    return " ".join(re.sub(r"[*_`]", "", value).split())


class _Builder:
    def __init__(self) -> None:
        self.sections: list[Section] = []
        self.heading = self.top = "Front matter"
        self.lines: list[str] = []
        self.pending: list[str] = []
        self.in_contract = self.in_sow = False

    def heading_line(self, level: int, raw: str) -> None:
        self.flush()
        heading = _clean_heading(raw)
        if level == 1 or heading.startswith("Contract Attachment: "):
            self.pending.append(heading)
        lowered = heading.lower()
        if "master services agreement" in lowered:
            self.in_contract = True
        if self.in_contract and lowered.startswith("exhibit") and "statement of work" in lowered:
            self.in_sow = True
        self.heading = heading
        if level == 1:
            self.top = heading

    def add(self, line: str) -> None:
        self.lines.append(line)

    def flush(self) -> None:
        body = "\n".join(self.lines).strip()
        if body:
            if self.pending and self.pending[-1] == self.heading:
                self.pending.pop()
            self.sections.append(Section(self.heading, self.top, body, self.in_contract, self.in_sow, tuple(self.pending)))
            self.pending.clear()
        self.lines = []

    def build(self, pdf_pages: list[str] | None = None) -> ExportText:
        self.flush()
        return ExportText(sections=self.sections, pdf_pages=pdf_pages)


def mark_contract_sections(text: ExportText, titles: list[str]) -> ExportText:
    """Apply the contract boundary to the extracted copy, even when a title leads straight into articles."""
    if not titles:
        return text
    names = {_clean_heading(title) for title in titles}
    marked = []
    active = sow = False
    for section in text.sections:
        if section.heading == "Footer":
            active = False
        if (names.intersection(section.leading_headings) or section.top == section.heading and section.top in names
                or section.heading.startswith("Contract Attachment: ") and section.heading in names):
            active, sow = True, False
        if active:
            heading = section.heading.lower()
            if heading.startswith("exhibit") and "statement of work" in heading:
                sow = True
            section = replace(section, in_contract=True, in_sow=sow)
        marked.append(section)
    return replace(text, sections=marked)


def from_markdown(markdown: str) -> ExportText:
    builder = _Builder()
    for line in markdown.splitlines():
        if CHART_MARKER_LINE_RE.match(line) or CHART_IMAGE_LINE_RE.match(line) or CHART_FIGURE_LINE_RE.match(line):
            continue
        match = MD_HEADING_RE.match(line)
        if match:
            builder.heading_line(len(match.group(1)), match.group(2))
        else:
            builder.add(line)
    return builder.build()


def from_docx(path: Path) -> ExportText:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(str(path))
    builder = _Builder()
    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            paragraph = Paragraph(child, document)
            style = paragraph.style.name if paragraph.style is not None else ""
            match = DOCX_HEADING_RE.match(style or "")
            text = paragraph.text if not match or match.group(1) else DOCX_SECTION_NUMBER_RE.sub("", paragraph.text)
            if match and text.strip():
                builder.heading_line(int(match.group(1)) if match.group(1) else 1, text)
            else:
                builder.add(paragraph.text)
        elif tag == "tbl":
            for row in Table(child, document).rows:
                builder.add(" | ".join(cell.text.strip() for cell in row.cells))
    builder.flush()
    footer_lines = [p.text for section in document.sections for part in (section.header, section.footer) for p in part.paragraphs if p.text.strip()]
    if footer_lines:
        builder.sections.append(Section("Footer", "Footer", "\n".join(footer_lines)))
    return ExportText(sections=builder.sections)


class _HtmlText(HTMLParser):
    BLOCK = {"p", "div", "li", "tr", "br", "table", "section", "ul", "ol", "blockquote", "pre"}
    HIDDEN = {"style", "script", "title", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.builder = _Builder()
        self.hidden = 0
        self.figures: list[bool] = []  # one flag per open <figure>: True for a chart figure
        self.heading_level: int | None = None
        self.heading_spans: list[bool] = []  # one flag per open <span> inside a heading: True for the section number
        self.buffer: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "figure":
            is_chart = "chart" in (dict(attrs).get("class") or "").split()
            self.figures.append(is_chart)
            if is_chart:
                self.hidden += 1
        elif tag == "svg":
            self.hidden += 1
        elif tag in self.HIDDEN:
            self.hidden += 1
        elif tag == "span" and self.heading_level:
            in_num = any(self.heading_spans) or "num" in (dict(attrs).get("class") or "").split()
            self.heading_spans.append(in_num)  # a span inside the number is part of the number
        elif re.fullmatch(r"h[1-6]", tag):
            self._line()
            self.heading_level = int(tag[1])
        elif tag in ("td", "th"):
            if "".join(self.buffer).strip():
                self.buffer.append(" | ")
        elif tag in self.BLOCK:
            self._line()

    def handle_endtag(self, tag):
        if tag == "figure":
            if self.figures and self.figures.pop():
                self.hidden = max(0, self.hidden - 1)
        elif tag == "svg":
            self.hidden = max(0, self.hidden - 1)
        elif tag in self.HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag == "span" and self.heading_spans:
            self.heading_spans.pop()
        elif self.heading_level and tag == f"h{self.heading_level}":
            heading = "".join(self.buffer).strip()
            self.buffer = []
            level, self.heading_level = self.heading_level, None
            self.heading_spans = []  # an unclosed number span must not swallow what follows the heading
            if heading:
                self.builder.heading_line(level, heading)
        elif tag in self.BLOCK:
            self._line()

    def handle_data(self, data):
        if not self.hidden and not any(self.heading_spans):
            self.buffer.append(data)

    def _line(self) -> None:
        if self.heading_level:
            return
        line = " ".join("".join(self.buffer).split())
        self.buffer = []
        if line:
            self.builder.add(line)


def from_print_html(html: str, pdf_pages: list[str] | None = None) -> ExportText:
    parser = _HtmlText()
    parser.feed(html)
    parser.close()
    parser._line()
    return parser.builder.build(pdf_pages)
