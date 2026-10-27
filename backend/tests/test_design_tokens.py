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


def test_numbered_sections():
    toc = ["Document Version History", "Engagement at a Glance", "Overview & Objectives", "Pricing", "Executive Summary",
           "Master Services Agreement"]
    nums = dt.numbered_sections(toc, msa_heading="Master Services Agreement")
    assert nums == {"Document Version History": None, "Engagement at a Glance": 1, "Overview & Objectives": 2,
                    "Pricing": 3, "Executive Summary": 4, "Master Services Agreement": None}
    assert "Table of Contents" not in nums and "1 Definitions" not in nums  # not TOC sections: never numbered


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


def _token_rgb() -> set[tuple[int, int, int]]:
    return {tuple(int(v[i:i + 2], 16) for i in (1, 3, 5)) for v in dt.COLORS.values()}


def test_every_rgba_in_the_css_is_a_token_colour() -> None:
    css = dt.print_css(preview=True, charts=True, visuals=True, header_left="T", header_right="C", footer_left="F", fonts="")
    found = re.findall(r"rgba\((\d+), (\d+), (\d+), [\d.]+\)", css)
    assert len(found) >= 3  # the section number, the cover sub-line and the preview shadow
    assert {tuple(map(int, rgb)) for rgb in found} <= _token_rgb()


def test_derived_colours_come_from_the_tokens() -> None:
    from app.services import docx_theme

    assert dt.tint(dt.COLORS["blue"], 1) == dt.COLORS["blue"] and dt.tint(dt.COLORS["blue"], 0) == dt.COLORS["white"]
    assert "#" + docx_theme.NUMBER_COLOR == dt.tint(dt.COLORS["blue"], dt.NUMBER_ALPHA) == "#98AAFD"
    series = dt.chart_theme()["series"]
    assert series[2] == dt.CHART_BLUE_TINT == dt.tint(dt.COLORS["blue"], 0.6)
    assert set(series) - {dt.CHART_BLUE_TINT} <= set(dt.COLORS.values())


def test_chart_theme_has_status_and_blue_ramps():
    """Design §5.11: chart_theme carries the page's status ramp and a five-step sequential blue ramp built from the house blue."""
    theme = dt.chart_theme()
    assert theme["status"] == {k: dt.COLORS[k] for k in ("good", "warn", "serious", "crit")}
    assert theme["ramp"] == list(dt.BLUE_RAMP) and len(dt.BLUE_RAMP) == 5 and dt.BLUE_RAMP[3] == dt.COLORS["blue"] and dt.BLUE_RAMP[4] == dt.COLORS["navy"]
    assert len({c.lower() for c in dt.BLUE_RAMP}) == 5  # five distinct steps, light to dark


def test_print_css_styles_the_table_figure():
    css = _css()
    assert "figure.chart.table-figure table {" in css and "figure.chart.table-figure td.mark {" in css


def test_break_rules_switch_off_removes_the_keep_rules_from_the_print_css(monkeypatch):
    kwargs = dict(preview=False, charts=False, visuals=False, header_left="T", header_right="C", footer_left="F", fonts="")
    assert dt.BREAK_RULES_ENABLED is True and dt.break_rules_css() == dt.KEEP_RULES_CSS and dt.KEEP_RULES_CSS in dt.print_css(**kwargs)
    monkeypatch.setattr(dt, "BREAK_RULES_ENABLED", False)  # read at every call: print_css is not cached
    assert dt.break_rules_css() == "" and dt.KEEP_RULES_CSS.strip() not in dt.print_css(**kwargs)
    assert ".keep-with-next" not in dt.print_css(**kwargs)
