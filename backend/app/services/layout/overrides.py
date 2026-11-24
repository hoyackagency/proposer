"""What the layout pass changes in one render of the print HTML. Every field is an HTML-stage change: the stored draft and
the stored Markdown are never touched, and a default LayoutOverrides leaves the render exactly as it was.

sentinels switches on the invisible page-measurement marks of a measuring render (never in a final HTML); the other
fields are the levers the pass pulls. Imports stdlib only, so the document renderer can import it without a cycle (prose_html
reaches the renderer's inline transform, and the signature matchers the export identity, inside the function, when it is
called)."""

import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class SectionInsert:
    """Added at the end of a section's content: after its last prose and above the template blocks that end it (the
    signature block, a kept block, a closing rule), never below the signatures. With a kind, html is the figure BODY (an
    <svg> or a <table>, never a <figure>): the renderer wraps it in <figure class="chart"> (class="chart table-figure" for a
    table), numbers it like the section's other figures and prints wording as its caption. With kind None the html prints as
    it is, takes no number (a pull line)."""

    heading: str
    html: str
    wording: str
    kind: str | None


@dataclass
class SectionReplace:
    """Replaces the section's prose with html; the heading stays. What the template put in the section stays too and prints
    after the replacement, in its original order: the chart and picture markers, the signature block, any other kept block
    (the glance tail; the contract's Signatures and Approval) and the rule that ends the Executive Summary. So html is the
    prose alone, never a signature. It may be several blocks (prose_html gives one per paragraph or list): the first joins
    the heading in its keep-with-next unit, and the rest flows after the unit."""

    heading: str
    html: str
    wording: str


@dataclass
class FillerInsert:
    """A new numbered section printed right after after_heading's section, on the same page when it fits: no page break.
    Its html is split like a replacement's: the first block (a paragraph, or a list) joins the heading in the keep-with-next
    unit, the rest flows after it."""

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


def is_signature_start(line: str) -> bool:
    """True for the first line of a signature block the export identity knows: its own, an earlier one or the legacy
    Hoyack block (a draft written under any of them is still recognised)."""
    from app.services.identity import current_identity, signature_first_lines

    return line.strip() in signature_first_lines(current_identity())


def is_signature_end(line: str) -> bool:
    """True for the closing line of a known signature block (the scheduling link, or the last line of a block without
    one)."""
    from app.services.identity import current_identity, signature_closing_lines

    return line.strip() in signature_closing_lines(current_identity())


def survives_replacement(line: str) -> bool:
    """The parser's test for a line of a section whose prose a SectionReplace replaced: a heading, a `<!--` marker, the
    signature block's first line and a rule are not prose and stay (the rest of the signature block follows the parser's own
    signature state)."""
    stripped = line.strip()
    return line.startswith("#") or stripped.startswith("<!--") or stripped == "---" or is_signature_start(line)


def split_prose_template(text: str, tail_labels: tuple[str, ...] = ()) -> tuple[str, str]:
    """(prose, template) of one section's text, split as the parser splits a replaced section (spec §5.6, ruling P72): the
    template blocks are the `<!--` marker lines, a known signature block (from its first line through its closing line, or up
    to a rule or heading), any rule, and, with tail_labels, the glance tail from its first label to the end. Everything else is
    the section's prose. Both halves are stripped; the layout kit's tightened text replaces the prose and the template stays."""
    prose: list[str] = []
    template: list[str] = []
    in_signature = in_tail = False
    for line in text.split("\n"):
        stripped = line.strip()
        if in_signature:
            if stripped == "---" or re.match(r"^#{1,6}\s", line):
                in_signature = False  # the signature ended without its link (Upwork-safe masking): this line is judged afresh
            else:
                template.append(line)
                in_signature = not is_signature_end(line)
                continue
        label = re.fullmatch(r"\*\*(.+?)\*\*", stripped)
        if in_tail or (label and label.group(1) in tail_labels):
            in_tail = True
            template.append(line)
        elif is_signature_start(line):
            in_signature = True
            template.append(line)
        elif stripped.startswith("<!--") or stripped == "---":
            template.append(line)
        else:
            prose.append(line)
    return "\n".join(prose).strip(), "\n".join(template).strip()


_BULLET = re.compile(r"^[-*]\s+(.*)$")
_NUMBERED = re.compile(r"^\d+\.\s+(.*)$")


def prose_html(text: str) -> str:
    """The renderer's own markup for plain prose (the layout kit's wording): blank lines separate blocks, a run of `- `/`* `
    lines is a <ul>, of `1. ` lines an <ol>, any other lines make one <p> joined by spaces. Lines are told apart one by one,
    as the renderer reads Markdown, and blocks are joined by newlines with the list tags on lines of their own. The inline
    markup goes through the renderer's own transform, so it cannot drift from it: backslash escapes (`snake\\_case`), `**bold**`,
    links, and a trailing double space as a line break. A text line right after list items starts a new paragraph."""
    from app.services.document_service import _inline_markdown  # the renderer imports this module: reached when called

    def inline(value: str) -> str:
        return _inline_markdown(value, Path("."))

    blocks: list[str] = []
    paragraph: list[str] = []
    items: list[str] = []
    list_tag: str | None = None

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append(f"<p>{inline(' '.join(paragraph).rstrip())}</p>")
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
            items.append(f"<li>{inline((bullet or numbered).group(1))}</li>")
        else:
            flush_list()
            paragraph.append(line + ("  " if raw.endswith("  ") else ""))  # a trailing double space is a hard line break
    flush_paragraph()
    flush_list()
    return "\n".join(blocks)
