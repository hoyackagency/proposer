import re

from app.services import design_tokens as dt

HEX = re.compile(r"#[0-9A-Fa-f]{6}\b")


def test_every_hex_in_print_css_is_a_token():
    css = dt.print_css(preview=False, charts=True, visuals=True, header_left="T", header_right="C", footer_left="F", fonts="")
    assert set(HEX.findall(css)) <= set(dt.COLORS.values()) | {"#D1D5DB"}


def test_font_names_in_css_are_the_token_fonts():
    css = dt.print_css(preview=False, charts=False, visuals=False, header_left="T", header_right="C", footer_left="F", fonts="")
    assert "Teko" in css and "Open Sans" in css and "Arial Narrow" in css and "Calibri" not in css


def test_font_face_data_embeds_five_faces():
    css = dt.font_face_css("data")
    assert css.count("@font-face") == 5 and css.count("data:font/ttf;base64,") == 5
    assert "font-style: italic" in css and "font-weight: 600" in css


def test_font_face_url_mode_uses_route():
    css = dt.font_face_css("url")
    assert css.count("/api/v1/assets/fonts/OpenSans-") == 4 and "data:" not in css


def test_page_margin_boxes_carry_escaped_strings():
    css = dt.print_css(preview=False, charts=False, visuals=False, header_left='Ti"tle</style>', header_right="Client", footer_left="Hoyack, LLC · Confidential", fonts="")
    assert '@top-left' in css and 'content: "Ti\\"tle"' in css and "</style>" not in css
    assert 'counter(page) " of " counter(pages)' in css and "@page :first" in css


def test_classify_paragraph():
    assert dt.classify_paragraph("Payment terms: 20% up front.") == dt.Callout("Payment terms:", "20% up front.")
    assert dt.classify_paragraph("- Payment terms: x").label == "Payment terms:"
    assert dt.classify_paragraph("Ongoing support (optional): Hoyack provides …").label == "Ongoing support (optional):"
    assert dt.classify_paragraph("The payment terms: are") is None and dt.classify_paragraph("Payment terms are") is None


def test_section_number_rules():
    heads = ["My Title", "Table of Contents", "Document Version History", "Engagement at a Glance", "Overview & Objectives",
             "Pricing", "Executive Summary", "Master Services Agreement", "1 Definitions"]
    nums = dt.section_number_rules(heads, glance_heading="Engagement at a Glance", msa_heading="Master Services Agreement")
    assert [nums[h] for h in heads] == [None, None, None, 1, 2, 3, 4, None, None]


def test_chart_theme_series_leads_with_blue_and_navy():
    t = dt.chart_theme()
    assert t["series"][:2] == [dt.COLORS["blue"], dt.COLORS["navy"]] and "Open Sans" in t["font"]


def _css():
    return dt.print_css(preview=False, charts=True, visuals=True, header_left="T", header_right="C", footer_left="F", fonts="")


def test_zebra_rows_exclude_the_toc_table():
    assert "table:not(.toc-table) tbody tr:nth-child(even) td" in _css()


def test_running_header_and_footer_rules_use_all_six_margin_boxes():
    css = _css()
    for box in ("@top-left", "@top-center", "@top-right", "@bottom-left", "@bottom-center", "@bottom-right"):
        assert box in css
    assert f"border-bottom: 0.75pt solid {dt.COLORS['navy']}" in css
    assert f"border-top: 0.5pt solid {dt.COLORS['rule']}" in css


def test_cover_band_internals():
    css = _css()
    assert ".cover-band img.logo" in css and ".cover-band.with-art" in css and ".cover-band .cover-sub" in css


def test_long_tables_may_break_with_a_repeating_header():
    css = _css()
    assert "thead { display: table-header-group; }" in css
    assert "table.long { page-break-inside: auto; }" in css
    assert "table:not(.long) { page-break-inside: avoid; }" in css


def test_heading_number_is_tinted_not_translucent():
    """Task 9: an `opacity` span is drawn in its own transparency group, which the PDF text layer reads after the rest
    of the page, so the body heading lost its number in the text ("Engagement at a Glance ... 1")."""
    css = dt._component_css()
    rule = css[css.index("h1 .num {"):]
    rule = rule[:rule.index("}")]
    assert "opacity" not in rule.split("*/")[-1] and "rgba(68, 101, 251, 0.55)" in rule
