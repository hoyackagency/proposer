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
