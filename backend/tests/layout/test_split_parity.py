"""Ruling P72: split_prose_template (the layout kit's prose/template split) and the parser's SectionReplace handling keep the
same template blocks. The parity runs the real parser, so drift in either one fails here."""

from html import escape
from pathlib import Path

import app.services.document_service as docs
from app.services.engagement import GLANCE_HEADING
from app.services.layout.overrides import LayoutOverrides, SectionReplace, prose_html, split_prose_template
from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE as EXECUTIVE_SIGNATURE_BLOCK

TMP = Path("/tmp")  # base_dir for synthetic Markdown without images
SIG_NO_LINK = "-Brandon Cross\nCEO, Hoyack LLC\nbrandon@hoyack.com"  # Upwork-safe masking removes the Calendly link: the signature then ends at a rule or heading


def _section(html: str, heading: str) -> str:
    start = html.index(f"{escape(heading)}</h1>")
    start = html.rindex("<section", 0, start)
    return html[start:html.index("</section>", start) + len("</section>")]


def _parity(heading: str, body: str) -> None:
    """The replaced render equals the render of the new prose followed by split_prose_template's template half."""
    tail = docs.GLANCE_TAIL_LABELS if heading == GLANCE_HEADING else ()
    prose, template = split_prose_template(body, tail_labels=tail)
    assert prose and template, "the case must have both halves"
    following = "# Issues You Face\n\nKept.\n"
    replaced = docs._markdown_text_to_print_html(f"# T\n\n# {heading}\n\n{body}\n\n{following}", TMP, "t", layout=LayoutOverrides(
        replaces=[SectionReplace(heading, prose_html("New prose."), "New prose.")]))
    expected = docs._markdown_text_to_print_html(f"# T\n\n# {heading}\n\nNew prose.\n\n{template}\n\n{following}", TMP, "t")
    assert "Old prose" not in replaced
    assert _section(replaced, heading) == _section(expected, heading)


def test_signature_through_the_calendly_line_and_the_closing_rule() -> None:
    _parity("Executive Summary", f"Old prose.\n\nMore old prose.\n\nWarm regards,\n\n{EXECUTIVE_SIGNATURE_BLOCK}\n\n---")


def test_signature_closed_by_a_rule() -> None:
    _parity("Executive Summary", f"Old prose.\n\n{SIG_NO_LINK}\n\n---")


def test_signature_closed_by_a_heading() -> None:
    _parity("Executive Summary", f"Old prose.\n\n{SIG_NO_LINK}")


def test_chart_markers_and_the_closing_rule() -> None:
    _parity("Overview & Objectives", "Old prose.\n\n<!-- chart:phases -->\n\nOld prose again.\n\n<!-- chart:hours -->\n\n---")


def test_a_sub_heading_is_replaced_prose() -> None:
    _parity("Overview & Objectives", "Old prose.\n\n## A sub-heading\n\nOld prose in it.\n\n<!-- chart:phases -->")


def test_the_glance_tail_stays_whole() -> None:
    _parity(GLANCE_HEADING, "Old prose.\n\n**Assumptions**\n\n- one\n\n**Out of scope**\n\n- two")
