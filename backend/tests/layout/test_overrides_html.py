"""The HTML-stage layout levers. Rendering only: the stored Markdown never changes."""

import html as html_mod
from pathlib import Path

import app.services.document_service as docs
from app.services.layout.overrides import LayoutOverrides, prose_html

TMP = Path("/tmp")  # base_dir for synthetic Markdown without images (as test_ws13_print_html does)


def _section(html: str, heading: str) -> str:
    """One numbered <section> by its heading text, as printed."""
    h1 = html.index(f"</span>{html_mod.escape(heading)}</h1>")
    start = html.rindex("<section", 0, h1)
    return html[start:html.index("</section>", start) + len("</section>")]


def test_compact_override_wins_over_estimate() -> None:
    long_issues = "y" * 4000  # over PAGE_UNIT_CAPACITY: the estimate packs nothing after it
    md = f"# T\n\n# Overview & Objectives\n\nshort\n\n# Issues You Face\n\n{long_issues}\n\n# Pricing\n\nshort\n"
    assert " compact" not in docs._markdown_text_to_print_html(md, TMP, "t")
    forced = docs._markdown_text_to_print_html(md, TMP, "t", layout=LayoutOverrides(compact_headings={"Issues You Face", "Pricing"}))
    assert '<section class="section issues compact density-body">' in forced
    assert '<section class="section pricing compact density-body">' in forced
    short = md.replace(long_issues, "short")  # the estimate packs Issues and Pricing here
    assert '<section class="section issues compact density-body">' in docs._markdown_text_to_print_html(short, TMP, "t")
    assert " compact" not in docs._markdown_text_to_print_html(short, TMP, "t", layout=LayoutOverrides(compact_headings=set()))
    # None means the renderer's own estimate; a default LayoutOverrides changes nothing.
    assert docs._markdown_text_to_print_html(short, TMP, "t", layout=LayoutOverrides()) == docs._markdown_text_to_print_html(short, TMP, "t")


def _parsed(text: str) -> str:
    """The parser's markup for text as the whole body of the Overview section, heading and section close left off."""
    rendered = _section(docs._parse_markdown(f"# T\n\n# Overview & Objectives\n\n{text}\n", TMP), "Overview & Objectives")
    return rendered[rendered.index("</h1>\n") + len("</h1>\n"):rendered.rindex("\n</section>")]


def test_prose_html_matches_the_parser_markup() -> None:
    text = "Para one **bold** here.\n\n- first\n- second\n\n1. step\n\nPara <two> & last."
    body = _parsed(text)
    # The keep-with-next wrapper closes after the first block ("<p>Para one…</p>\n</div>"): prose_html emits the parser's
    # block markup without the wrapper, so both assertions compare against the body with that one close stripped.
    unwrapped = body.replace("\n</div>", "", 1)
    assert "\n</div>" in body and prose_html(text) == unwrapped
    assert "<p>Para one <strong>bold</strong> here.</p>\n<ul>\n<li>first</li>\n<li>second</li>\n</ul>\n<ol>\n<li>step</li>\n</ol>" in unwrapped
    assert prose_html("") == "" and prose_html("x") == "<p>x</p>"
    # List lines are told apart line by line, as the parser does: a list that follows a text line with no blank line
    # between them is a list, not a run-on paragraph.
    lead_in = "We will:\n- a\n- b"
    assert prose_html(lead_in) == "<p>We will:</p>\n<ul>\n<li>a</li>\n<li>b</li>\n</ul>" == _parsed(lead_in).replace("\n</div>", "", 1)
    assert prose_html("* x\n* y\n\n2. next") == "<ul>\n<li>x</li>\n<li>y</li>\n</ul>\n<ol>\n<li>next</li>\n</ol>"
    assert prose_html("**Bold** is not a bullet.\nSecond line.") == "<p><strong>Bold</strong> is not a bullet. Second line.</p>"
