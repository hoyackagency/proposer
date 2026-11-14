"""A long proposal title steps the cover title down a size so the cover (band, art, prepared-for block and foot) stays
on page 1. Found on a 74-character title with cover art: three 40pt lines pushed the cover foot onto a blank page 2."""

import app.services.design_tokens as dt
import app.services.document_service as docs


def _cover(title: str) -> str:
    parts = ['<img class="cover-art" src="x" alt="">', f'<h1 class="proposal-title">{title}</h1>',
             '<p class="brand-line">Client</p>']
    return docs._cover_html(parts, "1.0")


def test_short_title_keeps_the_display_size() -> None:
    html = _cover("Probate Discovery for Real Estate Investment")
    assert '<h1 class="proposal-title">' in html


def test_long_title_steps_down_one_size() -> None:
    html = _cover("NetSuite Engineering and Customization Standards for Town &amp; Country Living")
    assert '<h1 class="proposal-title title-long">' in html


def test_very_long_title_steps_down_two_sizes() -> None:
    html = _cover("A " * 50 + "Very Long Proposal Title")
    assert '<h1 class="proposal-title title-xlong">' in html


def test_title_length_counts_text_not_entities() -> None:
    # 52 visible characters, but well over 52 with the &amp; entity counted raw.
    title = "Quarterly Reporting &amp; Close Automation for Acme"
    assert len(title.replace("&amp;", "&")) <= docs.COVER_TITLE_LONG_CHARS
    assert '<h1 class="proposal-title">' in _cover(title)


def test_print_css_carries_the_stepped_sizes() -> None:
    css = dt.print_css(preview=False, charts=False, visuals=True, header_left="", header_right="", footer_left="", fonts="")
    assert ".cover-band h1.title-long" in css and ".cover-band h1.title-xlong" in css
