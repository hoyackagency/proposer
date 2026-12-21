"""The Word side of the design tokens (WS13): styles, the font table, the running header and footer, the cover band,
numbered section headings, the native TOC field, tables, callouts, tiles and captions.

Everything here reads ``design_tokens``; ``document_service`` decides what goes into the document and in what order.
The ``PLAIN`` theme reproduces the pre-WS13 formatting exactly (the Gov export uses it and must not change).
Word cannot do everything the print HTML does; the approximations (a band that is a one-cell table, square tile
corners, an accent bar drawn as a paragraph border) are the ones the spec names.
"""

import logging
from pathlib import Path

from docx.document import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT, WD_TAB_LEADER
from docx.opc.constants import CONTENT_TYPE as CT
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from docx.text.paragraph import Paragraph
from lxml import etree

from app.services.design_tokens import (BASE_COLORS, COLORS, FONT_BODY, FONT_DISPLAY, HOYACK, NUMBER_ALPHA, PAGE, PLAIN,
                                        TILE_LONG_VALUE, TILE_LONG_WEIGHT, TYPE, Theme, fill, rgb, split_callout, tint, Callout)

LOGGER = logging.getLogger("app.docx_theme")

# The Hoyack logo in the cover band: 3.0 in, or 2.4 in when WS5 cover art sits under the band (the cover stays one page).
COVER_LOGO_IN = 3.0
COVER_LOGO_WITH_ART_IN = 2.4
COVER_BAND_MIN_IN = 3.3
COVER_BAND_WITH_ART_MIN_IN = 2.6
CLIENT_LOGO_MAX_IN = 1.1
SECTION_NUMBER_TAB_IN = 0.4
TEXT_WIDTH_IN = 8.5 - 2 * PAGE.side_in
SECTION_HEADING = "Section Heading"
TABLE_STYLE = "Proposal Table"  # a style name shows in Word's style list, so it names no company
TOC_ENTRY_STYLE = "TOC 1"
LEGAL_STYLE = "Legal"  # the MSA body (type.legal)
DENSE_STYLE = "Dense"  # the glance page, Appendices and Scope Limitations (type.dense)
# Word's "multiple" line spacing for the CSS line heights: Open Sans' own line gap is about 1.38 em, so CSS 1.45 reads
# as 1.05 in Word, 1.35 as 0.98 and 1.3 as 0.94.
WORD_LINE_SPACING = {"body": 1.05, "dense": 0.98, "legal": 0.94}
TOC_INSTRUCTION = 'TOC \\t "Section Heading,1" \\h \\z'
# The section number in a heading is the heading blue at 55 % over white, as the print HTML's .num (rgba, alpha 0.55);
# NUMBER_COLOR is it at the base palette.
NUMBER_COLOR = tint(BASE_COLORS["blue"], NUMBER_ALPHA).lstrip("#")


def number_color() -> str:
    """The section number's colour for the export identity's accent (hex without "#")."""
    return tint(COLORS["blue"], NUMBER_ALPHA).lstrip("#")


# Font table entries: Word substitutes the alternate (never Calibri) on a machine without the vendored fonts.
FONT_SUBSTITUTES = {
    FONT_DISPLAY: {"altName": "Arial Narrow", "panose1": None},
    FONT_BODY: {"altName": "Arial", "panose1": "020B0606030504020204"},
}
# CT_Settings children that follow w:updateFields in schema order (Word rejects out-of-order settings).
_SETTINGS_AFTER_UPDATE_FIELDS = ("hdrShapeDefaults", "footnotePr", "endnotePr", "compat", "docVars", "rsids", "mathPr",
                                 "attachedSchema", "themeFontLang", "clrSchemeMapping", "doNotIncludeSubdocsInStats",
                                 "doNotAutoCompressPictures", "forceUpgrade", "captions", "readModeInkLockDown",
                                 "smartTagType", "schemaLibrary", "shapeDefaults", "doNotEmbedSmartTags",
                                 "decimalSymbol", "listSeparator")


def _twips(points: float) -> str:
    return str(round(points * 20))


def _eighths(points: float) -> int:
    return round(points * 8)


def _clear_theme_fonts(r_fonts, name: str) -> None:
    if r_fonts is None:
        return
    for attr in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
        r_fonts.attrib.pop(qn(f"w:{attr}"), None)
    r_fonts.set(qn("w:cs"), name)


def _style_font(style, name: str, size: float | None = None, color: str | None = None, *, bold: bool | None = None,
                italic: bool | None = None, caps: bool | None = None) -> None:
    style.font.name = name
    _clear_theme_fonts(style.element.rPr.rFonts, name)
    if size is not None:
        style.font.size = Pt(size)
    if color is not None:
        style.font.color.rgb = rgb(color)
    if bold is not None:
        style.font.bold = bold
    if italic is not None:
        style.font.italic = italic
    if caps is not None:
        style.font.all_caps = caps


def _run(paragraph, text: str, *, font: str = FONT_BODY, size: float | None = None, color: str | RGBColor | None = None,
         bold: bool | None = None, italic: bool | None = None, caps: bool = False, tracking_em: float = 0.0):
    run = paragraph.add_run(text)
    run.font.name = font
    _clear_theme_fonts(run._r.rPr.rFonts, font)
    if size is not None:
        run.font.size = Pt(size)
    if color is not None:
        run.font.color.rgb = color if isinstance(color, RGBColor) else rgb(color)
    if bold is not None:
        run.bold = bold
    if italic is not None:
        run.italic = italic
    if caps:
        run.font.all_caps = True
    if tracking_em and size:
        spacing = OxmlElement("w:spacing")
        spacing.set(qn("w:val"), _twips(size * tracking_em))
        run._r.get_or_add_rPr().append(spacing)
    return run


def _insert_before(parent, element, successors: tuple[str, ...]) -> None:
    """Insert element into parent ahead of the first child named in successors (OOXML child order is a schema rule)."""
    tags = {qn(f"w:{tag}") for tag in successors}
    anchor = next((child for child in parent if child.tag in tags), None)
    if anchor is None:
        parent.append(element)
    else:
        anchor.addprevious(element)


_TC_PR_AFTER_SHD = ("noWrap", "tcMar", "textDirection", "tcFitText", "vAlign", "hideMark")


def _shade(cell, fill_hex: str) -> None:
    """Cell shading in schema position (shade_cell, kept byte-identical for the PLAIN theme, appends)."""
    tc_pr = cell._tc.get_or_add_tcPr()
    for existing in tc_pr.findall(qn("w:shd")):
        tc_pr.remove(existing)
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), fill_hex)
    _insert_before(tc_pr, shading, _TC_PR_AFTER_SHD)


def _border_element(container, tag: str, edges: dict[str, tuple[float, str] | None]):
    """Replace container's <tag> borders: edge -> (width in pt, hex colour) or None for no border."""
    existing = container.find(qn(f"w:{tag}"))
    if existing is not None:
        container.remove(existing)
    borders = OxmlElement(f"w:{tag}")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        if edge not in edges:
            continue
        node = OxmlElement(f"w:{edge}")
        spec = edges[edge]
        if spec is None:
            node.set(qn("w:val"), "nil")
        else:
            width, colour = spec
            node.set(qn("w:val"), "single")
            node.set(qn("w:sz"), str(_eighths(width)))
            node.set(qn("w:space"), "4" if tag == "pBdr" else "0")
            node.set(qn("w:color"), colour.lstrip("#"))
        borders.append(node)
    container.append(borders)
    return borders


def _paragraph_border(paragraph_or_style, edges: dict[str, tuple[float, str] | None]) -> None:
    element = paragraph_or_style.element if hasattr(paragraph_or_style, "type") else paragraph_or_style._p
    p_pr = element.get_or_add_pPr()
    borders = _border_element(p_pr, "pBdr", edges)
    p_pr.remove(borders)
    _insert_before(p_pr, borders, ("shd", "tabs", "suppressAutoHyphens", "kinsoku", "wordWrap", "overflowPunct",
                                   "topLinePunct", "autoSpaceDE", "autoSpaceDN", "bidi", "adjustRightInd", "snapToGrid",
                                   "spacing", "ind", "contextualSpacing", "mirrorIndents", "suppressOverlap", "jc",
                                   "textDirection", "textAlignment", "textboxTightWrap", "outlineLvl", "divId",
                                   "cnfStyle", "rPr", "sectPr", "pPrChange"))


def cell_borders(cell, edges: dict[str, tuple[float, str] | None]) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    borders = _border_element(tc_pr, "tcBorders", edges)
    tc_pr.remove(borders)
    _insert_before(tc_pr, borders, ("shd", *_TC_PR_AFTER_SHD))


def shade_cell(cell, fill_hex: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shading = tc_pr.find(qn("w:shd"))
    if shading is None:
        shading = OxmlElement("w:shd")
        tc_pr.append(shading)
    shading.set(qn("w:fill"), fill_hex)


def set_cell_margins(cell, top: int, bottom: int, start: int, end: int) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = tc_pr.first_child_found_in("w:tcMar")
    if tc_mar is None:
        tc_mar = OxmlElement("w:tcMar")
        tc_pr.append(tc_mar)
    for margin_name, value in {"top": top, "bottom": bottom, "start": start, "end": end}.items():
        node = tc_mar.find(qn(f"w:{margin_name}"))
        if node is None:
            node = OxmlElement(f"w:{margin_name}")
            tc_mar.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def apply_pricing_column_widths(table) -> None:
    if not table.rows or len(table.rows[0].cells) != 5:
        return
    headings = [cell.text.strip().lower() for cell in table.rows[0].cells]
    if headings != ["milestone", "scope", "hours", "estimate", "notes"]:
        return
    widths = [1.15, 2.45, 0.58, 0.82, 1.35]
    for row in table.rows:
        for cell, width in zip(row.cells, widths, strict=True):
            cell.width = Inches(width)
            tc_w = cell._tc.get_or_add_tcPr().first_child_found_in("w:tcW")
            if tc_w is None:
                tc_w = OxmlElement("w:tcW")
                cell._tc.get_or_add_tcPr().append(tc_w)
            tc_w.set(qn("w:w"), str(int(width * 1440)))
            tc_w.set(qn("w:type"), "dxa")


def set_density(paragraph, key: str) -> None:
    """A list item (List Bullet/Number keep their numbering) set in the type.dense / type.legal size and leading."""
    paragraph.paragraph_format.line_spacing = WORD_LINE_SPACING[key]
    for run in paragraph.runs:
        run.font.size = Pt(TYPE[key].size_pt)


def keep_block(paragraphs: list[Paragraph]) -> None:
    """Keep consecutive paragraphs on one page: each keeps its lines together and, but the last, stays with the next one
    (the last never drags the block onto the following section's page)."""
    for index, paragraph in enumerate(paragraphs):
        paragraph.paragraph_format.keep_together = True
        if index < len(paragraphs) - 1:
            paragraph.paragraph_format.keep_with_next = True


def add_field(paragraph, field_name: str) -> None:
    """A simple field (PAGE, NUMPAGES) whose cached result is "1" until Word or LibreOffice lays the document out."""
    run = paragraph.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = field_name
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    text = OxmlElement("w:t")
    text.text = "1"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.extend([begin, instr, separate, text, end])


def add_styled_field(paragraph, field_name: str, *, size: float, color: str) -> None:
    """A PAGE/NUMPAGES field split into begin/instruction/separate/result/end runs that each carry the formatting.
    add_field puts all five in one run, which LibreOffice draws in the paragraph's default size (the Gov footer keeps
    add_field unchanged)."""
    def run_with(*children, text: str | None = None):
        run = _run(paragraph, text or "", size=size, color=color)
        for child in children:
            run._r.append(child)

    instruction = OxmlElement("w:instrText")
    instruction.set(qn("xml:space"), "preserve")
    instruction.text = field_name
    run_with(_field_char("begin", dirty=False))
    run_with(instruction)
    run_with(_field_char("separate", dirty=False))
    run_with(text="1")
    run_with(_field_char("end", dirty=False))


def gap(doc: Document, points: float = 6) -> Paragraph:
    """An empty, short paragraph: keeps consecutive tables apart (Word and LibreOffice merge adjacent tables) and
    gives a table some air before the next paragraph."""
    paragraph = _tight(doc.add_paragraph(), after=0)
    paragraph.paragraph_format.line_spacing = Pt(points)
    return paragraph


def _table_width(table, inches: float) -> None:
    tbl_pr = table._tbl.tblPr
    width = tbl_pr.find(qn("w:tblW"))
    if width is None:
        width = OxmlElement("w:tblW")
        tbl_pr.append(width)
    width.set(qn("w:w"), str(int(inches * 1440)))
    width.set(qn("w:type"), "dxa")
    for row in table.rows:
        for cell in row.cells:
            cell.width = Inches(inches / len(row.cells))


def _no_table_borders(table) -> None:
    _border_element(table._tbl.tblPr, "tblBorders", {edge: None for edge in ("top", "left", "bottom", "right", "insideH", "insideV")})


def _tight(paragraph, before: float = 0, after: float = 0) -> Paragraph:
    paragraph.paragraph_format.space_before = Pt(before)
    paragraph.paragraph_format.space_after = Pt(after)
    return paragraph


# --- document-level ---------------------------------------------------------------------------------------------------

def apply_styles(doc: Document, theme: Theme) -> None:
    """The page geometry and the paragraph and table styles for theme. PLAIN is the pre-WS13 defaults (Aptos 10.5)."""
    section = doc.sections[0]
    section.different_first_page_header_footer = True
    if theme == PLAIN:
        section.top_margin = Inches(0.75)
        section.bottom_margin = Inches(0.75)
        section.left_margin = Inches(0.8)
        section.right_margin = Inches(0.8)
        style = doc.styles["Normal"]
        style.font.name = "Aptos"
        style.font.size = Pt(10.5)
        return
    section.top_margin, section.bottom_margin = Inches(PAGE.top_in), Inches(PAGE.bottom_in)
    section.left_margin = section.right_margin = Inches(PAGE.side_in)
    section.header_distance, section.footer_distance = Inches(PAGE.header_in), Inches(PAGE.footer_in)
    styles = doc.styles
    _doc_default_font(doc, FONT_BODY)

    normal = styles["Normal"]
    _style_font(normal, FONT_BODY, TYPE["body"].size_pt, "ink")
    normal.paragraph_format.space_after = Pt(6)
    # Open Sans' own line gap is generous: Word's 1.05 "multiple" reads like the print HTML's 1.45 line height.
    normal.paragraph_format.line_spacing = WORD_LINE_SPACING["body"]
    for name, key in ((LEGAL_STYLE, "legal"), (DENSE_STYLE, "dense")):
        density = styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
        density.base_style = normal
        density.font.size = Pt(TYPE[key].size_pt)
        density.paragraph_format.line_spacing = WORD_LINE_SPACING[key]
        density.paragraph_format.space_after = Pt(4)

    heading_1 = styles["Heading 1"]  # MSA articles (the numbered sections use "Section Heading", based on this)
    _style_font(heading_1, FONT_DISPLAY, TYPE["h1"].size_pt, "blue", bold=False)
    _tight(heading_1, before=18, after=8)
    _style_font(styles["Heading 2"], FONT_DISPLAY, TYPE["h2"].size_pt, "navy", bold=False)
    _tight(styles["Heading 2"], before=12, after=4)
    _style_font(styles["Heading 3"], FONT_BODY, TYPE["h3"].size_pt, "navy", bold=True)
    _tight(styles["Heading 3"], before=10, after=3)
    for name in ("Heading 1", "Heading 2", "Heading 3"):
        styles[name].paragraph_format.keep_with_next = True  # what the default template gives, pinned (break rules, §5.2)
    _style_font(styles["Title"], FONT_DISPLAY, TYPE["title"].size_pt, "navy", bold=False, caps=True)
    _style_font(styles["Caption"], FONT_BODY, TYPE["small"].size_pt, "grey", bold=False, italic=True)
    _tight(styles["Caption"], before=2, after=10)
    for name in ("List Bullet", "List Number"):
        _style_font(styles[name], FONT_BODY)
    _style_font(styles["TOC Heading"], FONT_DISPLAY, TYPE["h1"].size_pt, "blue", bold=False)
    _tight(styles["TOC Heading"], before=0, after=12)

    section_heading = styles.add_style(SECTION_HEADING, WD_STYLE_TYPE.PARAGRAPH)
    section_heading.base_style = heading_1
    section_heading.next_paragraph_style = normal
    section_heading.quick_style = True
    _style_font(section_heading, FONT_DISPLAY, TYPE["h1"].size_pt, "blue", bold=False)
    fmt = section_heading.paragraph_format
    fmt.space_before, fmt.space_after, fmt.keep_with_next = Pt(0), Pt(12), True
    fmt.tab_stops.add_tab_stop(Inches(SECTION_NUMBER_TAB_IN))
    _paragraph_border(section_heading, {"bottom": (1, COLORS["navy"])})
    outline = OxmlElement("w:outlineLvl")
    outline.set(qn("w:val"), "0")
    section_heading.element.get_or_add_pPr().append(outline)

    toc_entry = styles.add_style(TOC_ENTRY_STYLE, WD_STYLE_TYPE.PARAGRAPH)
    toc_entry.base_style = normal
    toc_entry.paragraph_format.space_after = Pt(4)
    toc_entry.paragraph_format.tab_stops.add_tab_stop(Inches(SECTION_NUMBER_TAB_IN))
    toc_entry.paragraph_format.tab_stops.add_tab_stop(Inches(TEXT_WIDTH_IN), WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.DOTS)

    _add_table_style(doc)


def _doc_default_font(doc: Document, name: str) -> None:
    defaults = doc.styles.element.find(qn("w:docDefaults"))
    r_fonts = defaults.find(f"{qn('w:rPrDefault')}/{qn('w:rPr')}/{qn('w:rFonts')}") if defaults is not None else None
    if r_fonts is not None:
        _clear_theme_fonts(r_fonts, name)
        r_fonts.set(qn("w:ascii"), name)
        r_fonts.set(qn("w:hAnsi"), name)


def _add_table_style(doc: Document) -> None:
    """TABLE_STYLE ("Proposal Table"): 0.5 pt rules between rows, no verticals, a navy header row with white 8 pt caps. The renderer
    also applies the header fill, zebra rows and the totals row as direct formatting, so viewers that ignore
    conditional table-style formatting (LibreOffice in places) show the same table."""
    style = doc.styles.add_style(TABLE_STYLE, WD_STYLE_TYPE.TABLE)
    style.base_style = doc.styles["Normal Table"]
    rule = COLORS["rule"].lstrip("#")
    navy = fill("navy")
    style.element.append(parse_xml(
        f'<w:pPr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:spacing w:before="0" w:after="40"/></w:pPr>'))
    style.element.append(parse_xml(
        f'<w:rPr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:sz w:val="{round(TYPE["table"].size_pt * 2)}"/></w:rPr>'))
    style.element.append(parse_xml(
        '<w:tblPr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:tblBorders>'
        f'<w:top w:val="single" w:sz="4" w:space="0" w:color="{rule}"/><w:left w:val="nil"/>'
        f'<w:bottom w:val="single" w:sz="4" w:space="0" w:color="{rule}"/><w:right w:val="nil"/>'
        f'<w:insideH w:val="single" w:sz="4" w:space="0" w:color="{rule}"/><w:insideV w:val="nil"/>'
        '</w:tblBorders>'
        '<w:tblCellMar><w:top w:w="100" w:type="dxa"/><w:left w:w="120" w:type="dxa"/>'
        '<w:bottom w:w="100" w:type="dxa"/><w:right w:w="120" w:type="dxa"/></w:tblCellMar>'
        '</w:tblPr>'))
    style.element.append(parse_xml(
        '<w:tblStylePr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" w:type="firstRow">'
        f'<w:rPr><w:b/><w:caps/><w:color w:val="FFFFFF"/><w:sz w:val="{round(TYPE["table_head"].size_pt * 2)}"/></w:rPr>'
        f'<w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="{navy}"/></w:tcPr>'
        '</w:tblStylePr>'))


def declare_fonts(doc: Document) -> None:
    """Teko and Open Sans in word/fontTable.xml with their substitutes, so Word picks Arial Narrow / Arial (not
    Calibri) where the fonts are missing. The fonts are not embedded (python-docx cannot)."""
    try:
        part = doc.part.part_related_by(RT.FONT_TABLE)
    except KeyError:
        blob = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                b'<w:fonts xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>')
        part = Part(PackURI("/word/fontTable.xml"), CT.WML_FONT_TABLE, blob, doc.part.package)
        doc.part.relate_to(part, RT.FONT_TABLE)
    root = part.element if hasattr(part, "element") else etree.fromstring(part.blob)
    for name, hints in FONT_SUBSTITUTES.items():
        for existing in root.findall(qn("w:font")):
            if existing.get(qn("w:name")) == name:
                root.remove(existing)
        font = OxmlElement("w:font")
        font.set(qn("w:name"), name)
        alt = OxmlElement("w:altName")
        alt.set(qn("w:val"), hints["altName"])
        font.append(alt)
        if hints["panose1"]:
            panose = OxmlElement("w:panose1")
            panose.set(qn("w:val"), hints["panose1"])
            font.append(panose)
        for tag, value in (("charset", "00"), ("family", "swiss"), ("pitch", "variable")):
            node = OxmlElement(f"w:{tag}")
            node.set(qn("w:val"), value)
            font.append(node)
        root.append(font)
    if not hasattr(part, "element"):
        part._blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def set_update_fields(doc: Document) -> None:
    """Ask Word to refresh fields on open (the TOC gains its page numbers), placed in schema order in settings.xml."""
    settings = doc.settings.element
    for existing in settings.findall(qn("w:updateFields")):
        settings.remove(existing)
    update = OxmlElement("w:updateFields")
    update.set(qn("w:val"), "true")
    successors = {qn(f"w:{tag}") for tag in _SETTINGS_AFTER_UPDATE_FIELDS}
    anchor = next((child for child in settings if child.tag in successors or child.tag == qn("m:mathPr")), None)
    if anchor is None:
        settings.append(update)
    else:
        anchor.addprevious(update)


def _clear_style_tabs(paragraph) -> None:
    """The Header/Footer styles carry centre and right tabs at 3.25 / 6.5 in; this paragraph uses one right tab only."""
    for tab in paragraph.style.paragraph_format.tab_stops:
        paragraph.paragraph_format.tab_stops.add_tab_stop(tab.position, WD_TAB_ALIGNMENT.CLEAR)
    paragraph.paragraph_format.tab_stops.add_tab_stop(Inches(TEXT_WIDTH_IN), WD_TAB_ALIGNMENT.RIGHT)


def add_header_footer(doc: Document, *, header_left: str, header_right: str, footer_left: str) -> None:
    """Pages 2+: title and "Confidential · Prepared for {client}" over a 0.75 pt navy rule; the organization's footer
    (footer_left, none when empty) and "Page n of N" under a hairline. The cover (different first page) has neither. All
    strings arrive Upwork-safe."""
    section = doc.sections[0]
    section.different_first_page_header_footer = True
    small, grey = TYPE["small"].size_pt, "grey"

    header = section.header.paragraphs[0]
    _clear_style_tabs(header)
    for text in (header_left, "\t", header_right):
        _run(header, text, size=small, color=grey)
    _paragraph_border(header, {"bottom": (0.75, COLORS["navy"])})

    footer = section.footer.paragraphs[0]
    _clear_style_tabs(footer)
    if footer_left:
        _run(footer, footer_left, size=small, color=grey)
    _run(footer, "\tPage ", size=small, color=grey)
    add_styled_field(footer, "PAGE", size=small, color=grey)
    _run(footer, " of ", size=small, color=grey)
    add_styled_field(footer, "NUMPAGES", size=small, color=grey)
    _paragraph_border(footer, {"top": (0.5, COLORS["rule"])})


# --- cover ------------------------------------------------------------------------------------------------------------

def _picture(paragraph, path: Path | None, **size) -> bool:
    """A picture in paragraph; a missing or unembeddable file is cosmetic and skipped."""
    if path is None or not Path(path).exists():
        return False
    try:
        paragraph.add_run().add_picture(str(path), **size)
        return True
    except Exception as exc:  # noqa: BLE001 - python-docx raises several image errors; any of them only loses the picture
        LOGGER.warning("skipping unembeddable image %s: %s", path, exc)
        return False


def add_cover_band(doc: Document, *, logo: Path | None, title: str, version: str, with_art: bool) -> None:
    """The navy band (a one-cell table: Word has no full-bleed block): logo, "PROPOSAL FOR" with the orange accent as
    its bottom border, the title and the version line."""
    table = doc.add_table(rows=1, cols=1)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _no_table_borders(table)
    _table_width(table, TEXT_WIDTH_IN)
    row = table.rows[0]
    row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
    row.height = Inches(COVER_BAND_WITH_ART_MIN_IN if with_art else COVER_BAND_MIN_IN)
    cell = row.cells[0]
    _shade(cell, fill("navy"))
    set_cell_margins(cell, top=720, bottom=720, start=720, end=720)
    _picture(_tight(cell.paragraphs[0], after=14), logo, width=Inches(COVER_LOGO_WITH_ART_IN if with_art else COVER_LOGO_IN))

    eyebrow = _tight(cell.add_paragraph(), after=10)
    _run(eyebrow, "Proposal for", font=FONT_DISPLAY, size=TYPE["eyebrow"].size_pt, color="blue", caps=True,
         tracking_em=TYPE["eyebrow"].tracking_em)
    # The 40 x 3 pt accent bar, approximated: a 3 pt orange rule under the eyebrow, about as wide as the eyebrow.
    eyebrow.paragraph_format.right_indent = Inches(TEXT_WIDTH_IN - 1.0 - 2.2)
    _paragraph_border(eyebrow, {"bottom": (3, COLORS["orange"])})

    heading = _tight(cell.add_paragraph(), after=6)
    heading.paragraph_format.line_spacing = 0.9
    _run(heading, title, font=FONT_DISPLAY, size=TYPE["title"].size_pt, color="white", caps=True)
    sub = _tight(cell.add_paragraph(), after=0)
    if version:
        _run(sub, f"Version {version}", size=13, color="white")


def add_cover_body(doc: Document, *, client_name: str, client_logo: Path | None, lines: list[str], url_line: str,
                   date_line: str, attention: str | None = None) -> None:
    """Under the band: "PREPARED FOR", the client logo and name, the prepared-by block (first line bold, the rest one paragraph with line breaks), the URL line
    and the date. Every string arrives Upwork-safe."""
    eyebrow = _tight(doc.add_paragraph(), before=18, after=4)
    _run(eyebrow, "Prepared for", font=FONT_DISPLAY, size=TYPE["eyebrow"].size_pt, color="grey", caps=True,
         tracking_em=TYPE["eyebrow"].tracking_em)
    if client_logo is not None:
        _picture(_tight(doc.add_paragraph(), after=4), client_logo, height=Inches(CLIENT_LOGO_MAX_IN))
    name = _tight(doc.add_paragraph(), after=14)
    _run(name, client_name, font=FONT_DISPLAY, size=30, color="navy")
    if attention:
        _run(_tight(doc.add_paragraph(), after=6), f'Attention: {attention}', color='ink_soft')
    if lines:
        _run(_tight(doc.add_paragraph(), after=6), lines[0], color="ink_soft", bold=True)
    if lines[1:]:
        # One paragraph with line breaks, as the pre-WS13 cover printed the company and address block.
        _run(_tight(doc.add_paragraph()), "\n".join(lines[1:]), color="ink_soft")
    if url_line:
        _run(_tight(doc.add_paragraph(), before=8, after=4), url_line, color="ink_soft")
    _run(_tight(doc.add_paragraph(), after=12), date_line, color="ink_soft", bold=True)


def add_cover_foot(doc: Document, *, left: str, right: str) -> None:
    """The cover foot: two cells under a 1 pt blue rule, small grey type."""
    table = doc.add_table(rows=1, cols=2)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _no_table_borders(table)
    _table_width(table, TEXT_WIDTH_IN)
    for cell, text, align in zip(table.rows[0].cells, (left, right), (WD_ALIGN_PARAGRAPH.LEFT, WD_ALIGN_PARAGRAPH.RIGHT),
                                 strict=True):
        cell_borders(cell, {"top": (1, COLORS["blue"]), "left": None, "bottom": None, "right": None})
        set_cell_margins(cell, top=80, bottom=0, start=0, end=0)
        paragraph = _tight(cell.paragraphs[0])
        paragraph.alignment = align
        _run(paragraph, text, size=TYPE["small"].size_pt, color="grey")


# --- headings and the TOC ----------------------------------------------------------------------------------------------

def add_section_heading(doc: Document, text: str, *, number: int | None, theme: Theme, level: int = 1,
                        page_break_before: bool = False, toc: bool = True) -> Paragraph:
    """HOYACK: a level-1 TOC heading is "Section Heading" ("3<tab>Pricing" when numbered; the MSA title and the version
    history are unnumbered); toc=False keeps "Heading 1" (MSA articles, authored # lines), so the TOC field and the
    PDF TOC list the same headings. Levels 2-3 are Heading 2/3. PLAIN: the pre-WS13 Heading n with coloured runs."""
    if theme == PLAIN:
        if page_break_before:
            doc.add_page_break()
        heading = doc.add_heading(text, level=level)
        for run in heading.runs:
            run.font.color.rgb = RGBColor(68, 99, 244) if level == 1 else RGBColor(34, 34, 34)
        return heading
    if level == 1 and toc:
        heading = doc.add_paragraph(style=SECTION_HEADING)
        if number is not None:
            heading.add_run(str(number)).font.color.rgb = RGBColor.from_string(number_color())
            heading.add_run("\t")
        heading.add_run(text)
    else:
        heading = doc.add_heading(text, level=level)
    if page_break_before:
        heading.paragraph_format.page_break_before = True
    return heading


def _field_char(kind: str, *, dirty: bool = True):
    char = OxmlElement("w:fldChar")
    char.set(qn("w:fldCharType"), kind)
    if kind == "begin" and dirty:
        char.set(qn("w:dirty"), "true")  # stale until updated: Word refreshes it (page numbers) on open
    return char


def add_toc_field(doc: Document, items: list[tuple[int | None, str]]) -> None:
    """A native TOC field over the "Section Heading" paragraphs. Its cached result is one "3<tab>Pricing" line per
    section (no page numbers: those come when Word updates the field), so a viewer that never updates still lists the
    sections."""
    entries = [(f"{number}\t{text}" if number is not None else text) for number, text in items] or [""]
    for index, entry in enumerate(entries):
        paragraph = doc.add_paragraph(style=TOC_ENTRY_STYLE)
        if index == 0:
            begin = paragraph.add_run()
            begin._r.append(_field_char("begin"))
            instr = paragraph.add_run()
            instruction = OxmlElement("w:instrText")
            instruction.set(qn("xml:space"), "preserve")
            instruction.text = f" {TOC_INSTRUCTION} "
            instr._r.append(instruction)
            paragraph.add_run()._r.append(_field_char("separate"))
        if entry:
            paragraph.add_run(entry)
        if index == len(entries) - 1:
            paragraph.add_run()._r.append(_field_char("end"))


# --- tables, callouts, tiles, captions ---------------------------------------------------------------------------------

def format_table(table, *, theme: Theme, header: bool = True, total_rows: frozenset[int] = frozenset(),
                 right_columns: frozenset[int] = frozenset()) -> None:
    """HOYACK: the TABLE_STYLE ("Proposal Table") style with direct header fill, zebra rows and bold-blue totals rows (total_rows, by
    row index) under a 1 pt navy rule; the header row repeats on a page break; right_columns (the Markdown `---:` columns) are
    right-aligned. header=False turns the style's first-row look off. PLAIN: the pre-WS13 table formatting, unchanged."""
    if theme == PLAIN:
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        table.autofit = True
        for row_index, row in enumerate(table.rows):
            row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
            row.height = Inches(0.28)
            for cell in row.cells:
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
                set_cell_margins(cell, top=90, bottom=90, start=110, end=110)
                if header and row_index == 0:
                    shade_cell(cell, "EEF2FF")
                for paragraph in cell.paragraphs:
                    paragraph.paragraph_format.space_before = Pt(0)
                    paragraph.paragraph_format.space_after = Pt(2)
                    for run in paragraph.runs:
                        run.font.size = Pt(9)
                        if header and row_index == 0:
                            run.bold = True
                            run.font.color.rgb = RGBColor(31, 41, 55)
        apply_pricing_column_widths(table)
        return

    table.style = TABLE_STYLE
    look = table._tbl.tblPr.find(qn("w:tblLook"))
    if look is None:
        look = OxmlElement("w:tblLook")
        table._tbl.tblPr.append(look)
    look.set(qn("w:firstRow"), "1" if header else "0")
    if not header:
        look.set(qn("w:val"), format(int(look.get(qn("w:val"), "04A0"), 16) & ~0x0020, "04X"))
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = True
    for row_index, row in enumerate(table.rows):
        row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))  # a content row never splits across pages
        row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
        row.height = Inches(0.26)
        is_header = header and row_index == 0
        is_total = row_index in total_rows and row_index > 0
        if is_header:
            flag = OxmlElement("w:tblHeader")
            row._tr.get_or_add_trPr().append(flag)
        for column, cell in enumerate(row.cells):
            set_cell_margins(cell, top=100, bottom=100, start=120, end=120)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
            if is_header:
                _shade(cell, fill("navy"))
            elif header and row_index % 2 == 0:
                _shade(cell, fill("zebra"))
            if is_total:
                cell_borders(cell, {"top": (1, COLORS["navy"])})
            for paragraph in cell.paragraphs:
                _tight(paragraph, after=2)
                if column in right_columns:
                    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                for run in paragraph.runs:
                    if is_header:
                        run.font.size = Pt(TYPE["table_head"].size_pt)
                        run.bold = True
                        run.font.all_caps = True
                        run.font.color.rgb = rgb("white")
                    else:
                        run.font.size = Pt(TYPE["table"].size_pt)
                        if is_total:
                            run.bold = True
                            run.font.color.rgb = rgb("blue")
    apply_pricing_column_widths(table)


def add_callout(doc: Document, label: str, body: str) -> None:
    """A callout card per recognised label (a paragraph joining "Payment terms: ..." and "Ongoing support (optional):
    ..." becomes two cards, as in the print HTML): one cell on the callout background with a 3 pt orange left edge, the
    label in Teko 14 pt navy and the body after it in the same paragraph, so each cell reads exactly as its part of the
    paragraph did ("Payment terms: ...")."""
    for part in split_callout(Callout(label, body)):
        table = doc.add_table(rows=1, cols=1)
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        _no_table_borders(table)
        _table_width(table, TEXT_WIDTH_IN)
        cell = table.rows[0].cells[0]
        _shade(cell, fill("callout_bg"))
        cell_borders(cell, {"top": None, "left": (3, COLORS["orange"]), "bottom": None, "right": None})
        set_cell_margins(cell, top=120, bottom=120, start=180, end=180)
        paragraph = _tight(cell.paragraphs[0])
        _run(paragraph, part.label, font=FONT_DISPLAY, size=14, color="navy")
        _run(paragraph, f" {part.body}" if part.body else "", size=TYPE["dense"].size_pt, color="ink")
        gap(doc)  # keeps two cards from merging into one table


def add_tiles(doc: Document, tiles: list[tuple[str, str]]) -> None:
    """The glance page's tile strip: one borderless row whose cells carry a 1 pt blue border (square corners: Word has
    no radius), a Teko 20 pt blue value over an 8 pt uppercase grey label. A value over TILE_LONG_VALUE characters
    sets at 15 pt in a cell TILE_LONG_WEIGHT times as wide as the others (the row keeps the text width), as the print
    HTML's .tile-value.long."""
    if not tiles:
        return
    table = doc.add_table(rows=1, cols=len(tiles))
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _no_table_borders(table)
    _table_width(table, TEXT_WIDTH_IN)
    long = [len(value) > TILE_LONG_VALUE for _label, value in tiles]
    weights = [TILE_LONG_WEIGHT if is_long else 1.0 for is_long in long]
    widths = [TEXT_WIDTH_IN * weight / sum(weights) for weight in weights]
    table.autofit = False
    for grid_col, inches in zip(table._tbl.tblGrid.gridCol_lst, widths, strict=True):
        grid_col.w = Inches(inches)
    spacing = OxmlElement("w:tblCellSpacing")
    spacing.set(qn("w:w"), "80")
    spacing.set(qn("w:type"), "dxa")
    _insert_tbl_cell_spacing(table, spacing)
    blue = (1, COLORS["blue"])
    for cell, (label, value), is_long, inches in zip(table.rows[0].cells, tiles, long, widths, strict=True):
        cell.width = Inches(inches)
        cell_borders(cell, {"top": blue, "left": blue, "bottom": blue, "right": blue})
        set_cell_margins(cell, top=100, bottom=100, start=140, end=140)
        _run(_tight(cell.paragraphs[0], after=2), value, font=FONT_DISPLAY, size=15 if is_long else 20, color="blue")
        _run(_tight(cell.add_paragraph()), label, size=TYPE["small"].size_pt, color="grey", caps=True, tracking_em=0.06)
    gap(doc, 10)


def _insert_tbl_cell_spacing(table, spacing) -> None:
    _insert_before(table._tbl.tblPr, spacing, ("tblInd", "tblBorders", "shd", "tblLayout", "tblCellMar", "tblLook"))


def caption(doc: Document, text: str, *, number: str | None) -> Paragraph:
    """A figure caption in the "Caption" style: "Figure 3.1 — {text}" when numbered, the bare text otherwise."""
    if number:
        text = f"Figure {number} — {text}" if text else f"Figure {number}"
    return doc.add_paragraph(text, style="Caption")
