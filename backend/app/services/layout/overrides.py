"""What the layout pass changes in one render of the print HTML. Every field is an HTML-stage change: the stored draft and
the stored Markdown are never touched, and a default LayoutOverrides leaves the render exactly as it was.

sentinels switches on the invisible page-measurement marks of a measuring render (never in a final HTML); the other
fields are the levers the pass pulls. Imports stdlib only, so the document renderer can import it without a cycle."""

import re
from dataclasses import dataclass, field
from html import escape


@dataclass
class SectionInsert:
    """Appended at the end of a section's content. With a kind, html is the figure BODY (an <svg> or a <table>, never a
    <figure>): the renderer wraps it in <figure class="chart"> (class="chart table-figure" for a table), numbers it like the
    section's other figures and prints wording as its caption. With kind None the html prints as it is, takes no number
    (a pull line)."""

    heading: str
    html: str
    wording: str
    kind: str | None


@dataclass
class SectionReplace:
    """Replaces the section's prose with html; the heading stays. What the template put in the section stays too and prints
    after the replacement, in its original order: the chart and picture markers, the signature block, any other kept block
    (the glance tail; the contract's Signatures and Approval) and the rule that ends the Executive Summary. So html is the
    prose alone, never a signature."""

    heading: str
    html: str
    wording: str


@dataclass
class FillerInsert:
    """A new numbered section printed right after after_heading's section, on the same page when it fits: no page break."""

    after_heading: str
    heading: str
    html: str
    wording: str


@dataclass
class LayoutOverrides:
    sentinels: bool = False
    compact_headings: set[str] | None = None  # the sections packed onto the page before them; None = the renderer's own estimate
    glance_fit_level: int = 0  # 0 none; 1 out-of-scope pointer; 2 + compact spacing; 3 + the lower chart (drawn by the caller, not here)
    inserts: list[SectionInsert] = field(default_factory=list)
    replaces: list[SectionReplace] = field(default_factory=list)
    filler: FillerInsert | None = None
    remove_spans: dict[str, list[str]] = field(default_factory=dict)  # heading -> prose spans to drop, only while they still match


_BULLET = re.compile(r"^[-*]\s+(.*)$")
_NUMBERED = re.compile(r"^\d+\.\s+(.*)$")


def _inline(value: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escape(value))


def prose_html(text: str) -> str:
    """The renderer's own markup for plain prose (the layout kit's wording): blank lines separate blocks, a run of `- `/`* `
    lines is a <ul>, of `1. ` lines an <ol>, any other lines make one <p> joined by spaces, `**x**` is <strong>. Lines are
    told apart one by one, as the renderer reads Markdown, and blocks are joined by newlines with the list tags on lines
    of their own. A text line right after list items starts a new paragraph."""
    blocks: list[str] = []
    paragraph: list[str] = []
    items: list[str] = []
    list_tag: str | None = None

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append(f"<p>{_inline(' '.join(paragraph))}</p>")
            paragraph.clear()

    def flush_list() -> None:
        nonlocal list_tag
        if list_tag:
            blocks.append("\n".join([f"<{list_tag}>", *items, f"</{list_tag}>"]))
            items.clear()
            list_tag = None

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            flush_paragraph()
            flush_list()
            continue
        bullet, numbered = _BULLET.match(line), _NUMBERED.match(line)
        if bullet or numbered:
            flush_paragraph()
            tag = "ul" if bullet else "ol"
            if list_tag != tag:
                flush_list()
                list_tag = tag
            items.append(f"<li>{_inline((bullet or numbered).group(1))}</li>")
        else:
            flush_list()
            paragraph.append(line)
    flush_paragraph()
    flush_list()
    return "\n".join(blocks)
