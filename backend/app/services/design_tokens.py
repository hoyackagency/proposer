"""Document design tokens: the one place colours, type, fonts and page geometry are defined.

Both renderers read from here: the HTML/PDF path through ``print_css`` and ``font_face_css``, the DOCX path through
``rgb``, ``fill`` and ``pt``. The charts take their palette from ``chart_theme``.
"""

import base64
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from docx.shared import Pt, RGBColor

REPO_ROOT = Path(__file__).resolve().parents[3]

Theme = Literal["hoyack", "plain"]
HOYACK: Theme = "hoyack"
PLAIN: Theme = "plain"

BASE_COLORS: dict[str, str] = {
    "navy": "#0F1B3D",
    "blue": "#4465FB",
    "orange": "#F76A0C",
    "ink": "#111827",
    "ink_soft": "#374151",
    "grey": "#6B7280",
    "rule": "#D8DCE6",
    "zebra": "#F4F6FC",
    "callout_bg": "#EEF2FF",
    "white": "#FFFFFF",
    # The catalog page's status colours (the heat map's zones). The house palette had no green, amber or red; retune them here.
    "good": "#0CA30C",
    "warn": "#FAB219",
    "serious": "#EC835A",
    "crit": "#D03B3B",
}
# The tokens an organization's brand colours replace (app.schemas.org_settings.BrandColors): navy is its primary, blue
# its accent, orange its highlight. The seed's brand colours are these base values.
BRAND_ROLES: dict[str, str] = {"navy": "primary", "blue": "accent", "orange": "highlight"}


class _Palette(Mapping[str, str]):
    """The palette an export draws with: BASE_COLORS, with navy, blue and orange from the export identity's colours
    (app.services.identity.current_identity; unbound, the seed's, which are the base values). Read at lookup time, so
    a renderer inside an identity scope draws in that organization's colours."""

    def __getitem__(self, name: str) -> str:
        role = BRAND_ROLES.get(name)
        if role is None:
            return BASE_COLORS[name]
        from app.services.identity import current_identity  # identity -> seed -> design_tokens: imported here

        return getattr(current_identity().settings.colors, role)

    def __iter__(self) -> Iterator[str]:
        return iter(BASE_COLORS)

    def __len__(self) -> int:
        return len(BASE_COLORS)


COLORS: Mapping[str, str] = _Palette()
# Chart axis lines are the one colour outside the palette (a lighter grey than the table rule).
CHART_AXIS = "#D1D5DB"


def tint(hex_colour: str, strength: float) -> str:
    """A token colour laid over white at ``strength`` (0..1), as an opaque hex: what CSS draws for that colour at that
    alpha on a white page. Word has no translucent text, so the DOCX takes the tint."""
    channels = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(f"{round(c * strength + 255 * (1 - strength)):02X}" for c in channels)


# The section number in a heading: the heading blue at 55 % (the HTML draws rgba(blue, 0.55), Word this opaque tint).
NUMBER_ALPHA = 0.55


def chart_blue_tint() -> str:
    """The third chart series: a light tint of the brand blue (the export identity's accent)."""
    return tint(COLORS["blue"], 0.6)


def blue_ramp() -> tuple[str, ...]:
    """The page's sequential blue ramp q1-q5, light to dark, built from the brand blue and navy (design §5.11)."""
    blue = COLORS["blue"]
    return (tint(blue, 0.25), tint(blue, 0.45), tint(blue, 0.7), blue, COLORS["navy"])


# The two above at the base palette (what an unbound scope draws).
CHART_BLUE_TINT = tint(BASE_COLORS["blue"], 0.6)
BLUE_RAMP = (tint(BASE_COLORS["blue"], 0.25), tint(BASE_COLORS["blue"], 0.45), tint(BASE_COLORS["blue"], 0.7),
             BASE_COLORS["blue"], BASE_COLORS["navy"])
# A glance tile value longer than this many characters sets smaller (15 pt, not 20) in a wider tile, in both renderers.
TILE_LONG_VALUE = 14
TILE_LONG_WEIGHT = 1.7  # the long tile's width relative to the others

FONT_DISPLAY = "Teko"
FONT_DISPLAY_FALLBACK = ("Arial Narrow", "Arial")
FONT_BODY = "Open Sans"
FONT_BODY_FALLBACK = ("Arial",)


def font_stack(kind: Literal["display", "body"]) -> str:
    if kind == "display":
        names = (FONT_DISPLAY, *FONT_DISPLAY_FALLBACK)
    else:
        names = (FONT_BODY, *FONT_BODY_FALLBACK)
    return ", ".join(f'"{name}"' if " " in name else name for name in names) + ", sans-serif"


@dataclass(frozen=True)
class TypeStyle:
    size_pt: float
    line_height: float
    family: str
    weight: int
    uppercase: bool = False
    tracking_em: float = 0.0


TYPE: dict[str, TypeStyle] = {
    "title": TypeStyle(40, 1.0, FONT_DISPLAY, 500, uppercase=True),
    "h1": TypeStyle(26, 1.1, FONT_DISPLAY, 500),
    "h2": TypeStyle(15, 1.2, FONT_DISPLAY, 500),
    "h3": TypeStyle(11.5, 1.3, FONT_BODY, 700),
    "body": TypeStyle(10.5, 1.45, FONT_BODY, 400),
    "dense": TypeStyle(9.5, 1.35, FONT_BODY, 400),
    "legal": TypeStyle(9, 1.3, FONT_BODY, 400),
    "small": TypeStyle(8, 1.3, FONT_BODY, 400),
    "eyebrow": TypeStyle(15, 1.2, FONT_DISPLAY, 500, uppercase=True, tracking_em=0.18),
    "table": TypeStyle(9, 1.35, FONT_BODY, 400),
    "table_head": TypeStyle(8, 1.3, FONT_BODY, 700, uppercase=True, tracking_em=0.06),
}


@dataclass(frozen=True)
class Page:
    size: str
    top_in: float
    side_in: float
    bottom_in: float
    header_in: float
    footer_in: float


PAGE = Page(size="Letter", top_in=0.75, side_in=0.72, bottom_in=0.85, header_in=0.3, footer_in=0.35)
RADIUS_PT = 8
SPACE_PT = (4, 8, 12, 18, 24)

FONTS_DIR = REPO_ROOT / "assets" / "fonts"
FONT_FILES: dict[tuple[str, int, str], str] = {
    (FONT_DISPLAY, 500, "normal"): "Teko-Medium.ttf",
    (FONT_BODY, 400, "normal"): "OpenSans-Regular.ttf",
    (FONT_BODY, 400, "italic"): "OpenSans-Italic.ttf",
    (FONT_BODY, 600, "normal"): "OpenSans-SemiBold.ttf",
    (FONT_BODY, 700, "normal"): "OpenSans-Bold.ttf",
}

for _file in FONT_FILES.values():
    if not (FONTS_DIR / _file).is_file():
        raise RuntimeError(f"design_tokens: missing font file {FONTS_DIR / _file}")


@lru_cache(maxsize=None)
def _font_data_uri(file: str) -> str:
    encoded = base64.b64encode((FONTS_DIR / file).read_bytes()).decode("ascii")
    return f"data:font/ttf;base64,{encoded}"


def font_face_css(mode: Literal["data", "url"], url_prefix: str = "/api/v1/assets/fonts/") -> str:
    """The @font-face rules: base64 data URIs for the print HTML, route URLs for the preview."""
    rules = []
    for (family, weight, style), file in FONT_FILES.items():
        # The original preview URLs may be cached for a year without the font CORS header.
        source = _font_data_uri(file) if mode == "data" else f"{url_prefix}{file}?v=2"
        rules.append(
            f'@font-face {{ font-family: "{family}"; font-style: {style}; font-weight: {weight}; '
            f'src: url("{source}") format("truetype"); }}'
        )
    return "\n".join(rules) + "\n"


def css_string(value: str) -> str:
    """Escape text for use inside a double-quoted CSS ``content:`` string."""
    cleaned = re.sub(r"<[^>]*>", "", value)  # whole tags go (so "</style>" cannot leave "/style" behind)
    cleaned = cleaned.replace("<", "").replace(">", "")
    cleaned = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    return re.sub(r"[\r\n]+", " ", cleaned)


CHART_FIGURE_CSS = f"""
figure.chart {{ margin: 10px 0 14px; page-break-inside: avoid; break-inside: avoid; }}
figure.chart svg {{ display: block; width: 100%; height: auto; }}
figure.chart figcaption {{ font-size: 9pt; color: {COLORS["grey"]}; }}
"""
# WS5 visuals: full-width art. With cover art the band shrinks (.cover-band.with-art) so the cover stays on one page.
VISUAL_CSS = f"""
img.cover-art {{ display: block; width: 100%; max-width: 6.5in; height: auto; margin: 0.06in auto 0.04in; }}
figure.visual {{ margin: 0.04in 0 0.16in; page-break-inside: avoid; break-inside: avoid; }}
figure.visual img {{ display: block; width: 100%; height: auto; }}
figure.visual-concept figcaption {{ font-size: 9pt; color: {COLORS["grey"]}; margin-top: 0.04in; }}
h1 + figure.visual-banner {{ break-before: avoid; page-break-before: avoid; }}
"""

# The token-styled body's charts (print_css adds this after CHART_FIGURE_CSS only when charts print; the Gov renderer
# keeps CHART_FIGURE_CSS alone). Calibrated 2026-10-22 (document_service page-unit comment): charts sit a little
# narrower than the text column, centred, with tighter margins; the glance chart is drawn at GLANCE_CHART_HEIGHT_PX so
# the glance page holds the tiles, both tables, the terms callout and the chart; numbered captions are type.small.
TOKEN_CHART_CSS = f"""
.section figure.chart {{ margin: {SPACE_PT[0]}pt 0 {SPACE_PT[1]}pt; }}
.section figure.chart svg {{ margin: 0 auto; width: 92%; }}
.section.glance figure.chart {{ margin: {SPACE_PT[0]}pt 0 {SPACE_PT[1] - 2}pt; }}
figure.chart figcaption.numbered {{ font-size: {TYPE["small"].size_pt}pt; }}
"""
# The glance investment chart's drawn height: 1.9 in at 96 dpi, the footprint the glance one-page tests were calibrated
# on (2026-10-22). charts.BUILDERS["investment"] passes it to data.investment_spec, so the SVG is drawn at this height
# and never scaled by CSS: a CSS cap on the 300 px drawing shrank its 10 px labels to 4.6 pt in print.
GLANCE_CHART_HEIGHT_PX = 182
# The glance fit's last step (spec §5.3a) draws the same chart this tall instead: drawn at this height, never scaled by
# CSS, so its 10 px labels stay 10 px and the plot area is what gets shorter.
GLANCE_CHART_FIT_HEIGHT_PX = 140

# Dev switch (scripts/render_samples.py --break-rules off, the "before" of the before/after render): the API never turns it off.
BREAK_RULES_ENABLED: bool = True

# Break rules (spec §5.2). The classes are emitted by document_service._parse_markdown around a heading and
# its first block (keep-with-next) and around the kept blocks (keep-together: the glance tail, the signature and
# approval blocks). A long table splits across pages with its header repeated, so a unit whose block is one never avoids a
# break. The adjacency rules act on their own in the Gov renderer, which emits no classes.
KEEP_RULES_CSS = """
.keep-with-next, .keep-together { break-inside: avoid; page-break-inside: avoid; }
.keep-with-next:has(table.long) { break-inside: auto; page-break-inside: auto; }
h1 + p, h1 + ul, h1 + ol, h1 + table, h2 + p, h2 + ul, h2 + ol, h2 + table, h3 + p, h3 + ul, h3 + ol, h3 + table { break-before: avoid; page-break-before: avoid; }
p { orphans: 3; widows: 3; }
.keep-with-previous { break-before: avoid; page-break-before: avoid; }
.keep-with-next + table { break-before: avoid; page-break-before: avoid; }
.approval-tail .keep-with-previous { break-before: auto; page-break-before: auto; }
"""

def break_rules_css() -> str:
    """KEEP_RULES_CSS, or "" when BREAK_RULES_ENABLED is off; read at every call (print_css is not cached)."""
    return KEEP_RULES_CSS if BREAK_RULES_ENABLED else ""


# The layout pass's rules (spec §5.3, §5.6), part of every print stylesheet: inert until the pass prints the classes they
# select. The glance rules are the fit's second step: the same page with its table, paragraph, list, tile and chart
# spacing tightened (the .section.glance values in _component_css, a notch down). A pull line is a callout in the display
# face; a table placed as a figure sits in the figure's frame; the label under a filler section's heading says the
# section is Hoyack's proposal. A filler section has no rule of its own: the `compact` class already removes the page
# break. Token colours and sizes only.
def layout_css() -> str:
    return f"""
.section.glance.glance-compact table {{ margin: 0.02in 0 0.06in; }}
.section.glance.glance-compact th, .section.glance.glance-compact td {{ padding: 2pt 5pt; }}
.section.glance.glance-compact p {{ margin-bottom: {SPACE_PT[0]}pt; }}
.section.glance.glance-compact li {{ margin-bottom: 1pt; }}
.section.glance.glance-compact .tiles {{ margin: {SPACE_PT[0] - 2}pt 0 {SPACE_PT[0]}pt; }}
.section.glance.glance-compact figure.chart {{ margin: {SPACE_PT[0] - 2}pt 0 {SPACE_PT[0]}pt; }}
.pull-line {{
  background: {COLORS["callout_bg"]};
  border-left: 3pt solid {COLORS["orange"]};
  border-radius: 0 {RADIUS_PT}pt {RADIUS_PT}pt 0;
  margin: {SPACE_PT[2]}pt 0;
  padding: {SPACE_PT[1]}pt {SPACE_PT[2]}pt;
  font-family: {font_stack("display")};
  font-size: 15pt;
  line-height: 1.15;
  color: {COLORS["navy"]};
  break-inside: avoid;
  page-break-inside: avoid;
}}
figure.chart.table-figure table {{ margin: 0 0 {SPACE_PT[0]}pt; }}
figure.chart.table-figure td.mark {{ text-align: center; }}
figure.chart.table-figure .fig-title {{
  font-family: {font_stack("display")};
  font-size: 13pt;
  color: {COLORS["navy"]};
  margin: 0 0 2pt;
}}
.proposed-label {{
  font-size: {TYPE["small"].size_pt}pt;
  font-style: italic;
  color: {COLORS["grey"]};
  margin: -{SPACE_PT[0]}pt 0 {SPACE_PT[1]}pt;
}}
"""


CALLOUT_LABELS = ("Payment terms:", "Ongoing support (optional):")


@dataclass(frozen=True)
class Callout:
    label: str
    body: str


def split_callout(callout: Callout) -> list[Callout]:
    """One callout per recognised label: the frozen Markdown can join "Payment terms: ..." and "Ongoing support
    (optional): ..." into one paragraph, which renders as two consecutive cards (each still reads "Label: body")."""
    parts = [callout]
    while True:
        last = parts[-1]
        hits = [(last.body.find(label), label) for label in CALLOUT_LABELS]
        hits = [(index, label) for index, label in hits if index > 0 and last.body[index - 1].isspace()]
        if not hits:
            return parts
        index, label = min(hits)
        parts[-1] = Callout(last.label, last.body[:index].rstrip())
        parts.append(Callout(label, last.body[index + len(label):].strip()))


def classify_paragraph(text: str) -> Callout | None:
    """A paragraph (or bullet) that starts with a recognised label is a callout; anything else is not."""
    stripped = text.strip()
    if stripped.startswith("- "):
        stripped = stripped[2:].lstrip()
    for label in CALLOUT_LABELS:
        if stripped.startswith(label):
            return Callout(label, stripped[len(label):].strip())
    return None


_UNNUMBERED_FRONT_MATTER = ("Table of Contents", "Document Version History")


def numbered_sections(toc_items: list[str], *, msa_heading: str, contract_headings=()) -> dict[str, int | None]:
    """The section numbers both renderers print: the table-of-contents sections this document contains, 1..n in order.

    Only TOC sections are numbered (an authored ``# `` line in a draft body, the cover title and an MSA's own articles
    never are, whatever the MSA template calls its title). Front matter and the MSA itself map to None. The glance page
    is numbered like any other section. A heading absent from the result is not a section.
    """
    numbers: dict[str, int | None] = {}
    counter = 0
    for heading in toc_items:
        if heading == msa_heading or heading in contract_headings:
            numbers[heading] = None
            numbers.update(dict.fromkeys(item for item in toc_items if item in contract_headings))
            break
        if heading in _UNNUMBERED_FRONT_MATTER:
            numbers[heading] = None
            continue
        counter += 1
        numbers[heading] = counter
    return numbers


def chart_theme() -> dict:
    return {
        "font": font_stack("body"),
        "title": COLORS["ink"],
        "label": COLORS["ink_soft"],
        "axis": CHART_AXIS,
        "source": COLORS["grey"],
        "series_light": COLORS["callout_bg"],
        "series": [COLORS["blue"], COLORS["navy"], chart_blue_tint(), COLORS["grey"], COLORS["orange"]],
        "status": {k: COLORS[k] for k in ("good", "warn", "serious", "crit")},
        "ramp": list(blue_ramp()),
    }


def rgb(name: str) -> RGBColor:
    return RGBColor.from_string(COLORS[name].lstrip("#"))


def fill(name: str) -> str:
    return COLORS[name].lstrip("#")


def pt(key: str) -> Pt:
    return Pt(TYPE[key].size_pt)


def _rgba(hex_colour: str, alpha: float) -> str:
    """A token colour with transparency, as CSS rgba()."""
    r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return f"rgba({r}, {g}, {b}, {alpha})"


def _type_css(key: str) -> str:
    style = TYPE[key]
    family = font_stack("display" if style.family == FONT_DISPLAY else "body")
    rules = f"font-family: {family}; font-size: {style.size_pt}pt; line-height: {style.line_height}; font-weight: {style.weight};"
    if style.uppercase:
        rules += " text-transform: uppercase;"
    if style.tracking_em:
        rules += f" letter-spacing: {style.tracking_em}em;"
    return rules


def _root_css() -> str:
    lines = [f"  --color-{name.replace('_', '-')}: {value};" for name, value in COLORS.items()]
    lines.append(f"  --font-display: {font_stack('display')};")
    lines.append(f"  --font-body: {font_stack('body')};")
    lines.append(f"  --radius-card: {RADIUS_PT}pt;")
    lines.extend(f"  --space-{index + 1}: {value}pt;" for index, value in enumerate(SPACE_PT))
    return ":root {\n" + "\n".join(lines) + "\n}\n"


HEADER_GAP_PT = 6


def _page_css(header_left: str, header_right: str, footer_left: str) -> str:
    box = f'font: {TYPE["small"].size_pt}pt {font_stack("body")}; color: {COLORS["grey"]};'
    # The three abutting boxes on each side draw one continuous rule; HEADER_GAP_PT (the boxes' bottom margin) keeps
    # the body (a chart title, a section heading) off it.
    top = (f'vertical-align: bottom; padding-bottom: 4pt; margin-bottom: {HEADER_GAP_PT}pt; '
           f'border-bottom: 0.75pt solid {COLORS["navy"]};')
    bottom = f'vertical-align: top; padding-top: 4pt; border-top: 0.5pt solid {COLORS["rule"]};'
    return f"""@page {{
  size: {PAGE.size};
  margin: {PAGE.top_in}in {PAGE.side_in}in {PAGE.bottom_in}in {PAGE.side_in}in;
  @top-left {{ content: "{css_string(header_left)}"; {box} {top} }}
  @top-center {{ content: ""; {box} {top} }}
  @top-right {{ content: "{css_string(header_right)}"; {box} {top} }}
  @bottom-left {{ content: "{css_string(footer_left)}"; {box} {bottom} }}
  @bottom-center {{ content: ""; {box} {bottom} }}
  @bottom-right {{ content: "Page " counter(page) " of " counter(pages); {box} {bottom} }}
}}
@page :first {{
  margin: 0;
  @top-left {{ content: ""; border: 0; }}
  @top-center {{ content: ""; border: 0; }}
  @top-right {{ content: ""; border: 0; }}
  @bottom-left {{ content: ""; border: 0; }}
  @bottom-center {{ content: ""; border: 0; }}
  @bottom-right {{ content: ""; border: 0; }}
}}
"""


def _component_css() -> str:
    c = COLORS
    return f"""
* {{ box-sizing: border-box; }}
body {{
  color: {c["ink"]};
  margin: 0;
  /* Open Sans would set "fi"/"fl" as ligature glyphs, which the PDF text layer (copy-paste, the export check's page
     text, the TOC page finder) then reads as U+FB01/U+FB02. */
  font-variant-ligatures: no-common-ligatures;
  {_type_css("body")}
}}
.density-body {{ {_type_css("body")} }}
.density-dense {{ {_type_css("dense")} }}
.density-legal {{ {_type_css("legal")} }}
h1 {{
  color: {c["blue"]};
  {_type_css("h1")}
  border-bottom: 1pt solid {c["navy"]};
  padding-bottom: 3pt;
  margin: 0 0 {SPACE_PT[1]}pt;
  page-break-after: avoid;
  break-after: avoid;
}}
h1 .num {{
  /* A translucent colour, not opacity: an opacity span is drawn in its own transparency group, which the PDF text
     layer reads after the rest of the page, so the heading would lose its number there. */
  color: {_rgba(c["blue"], NUMBER_ALPHA)};
  margin-right: 3pt;
}}
h2 {{
  color: {c["navy"]};
  {_type_css("h2")}
  margin: 12pt 0 4pt;
  page-break-after: avoid;
  break-after: avoid;
}}
h3 {{
  color: {c["navy"]};
  {_type_css("h3")}
  margin: 8pt 0 4pt;
  page-break-after: avoid;
  break-after: avoid;
}}
p {{
  margin: 0 0 {SPACE_PT[1]}pt;
  orphans: 3;
  widows: 3;
}}
ul, ol {{
  margin: 0 0 {SPACE_PT[1]}pt 0.24in;
  padding-left: 0.2in;
}}
li {{
  margin: 0 0 {SPACE_PT[0]}pt;
}}
table {{
  border-collapse: collapse;
  width: 100%;
  margin: {SPACE_PT[1] - 2}pt 0 {SPACE_PT[2] - 2}pt;
  {_type_css("table")}
}}
table:not(.long) {{ page-break-inside: avoid; }}
table.long {{ page-break-inside: auto; }}
thead {{ display: table-header-group; }}
tr {{ page-break-inside: avoid; }}
th, td {{
  border: 0;
  border-bottom: 0.5pt solid {c["rule"]};
  padding: 3.5pt 6pt;
  vertical-align: top;
  text-align: left;
}}
th.r, td.r {{ text-align: right; }}
th {{
  background: {c["navy"]};
  color: {c["white"]};
  {_type_css("table_head")}
}}
table:not(.toc-table) tbody tr:nth-child(even) td {{ background: {c["zebra"]}; }}
tr.total td {{
  border-top: 1pt solid {c["navy"]};
  color: {c["blue"]};
  font-weight: 700;
}}
.msa table td {{
  padding: 12px 10px;
}}
.msa table.approval-table tbody tr.approval-row > td {{
  padding: 0;
  border: 0;
  background: transparent;
  {_type_css("legal")}
}}
.msa table.approval-table tbody tr.approval-final-row.even > td {{ background: {c["zebra"]}; }}
.msa table.approval-table > tbody:not(.approval-tail) > tr:nth-last-child(2) > td {{ padding-bottom: 12px; }}
.msa table tr:nth-last-child(-n+2) td {{
  padding-bottom: 20px;
}}
.toc-table {{
  border-collapse: collapse;
  margin-bottom: 0.22in;
  margin-top: 0.12in;
  width: 100%;
}}
.toc-table td {{
  background: transparent;
  border: 0;
  border-bottom: 1px dotted {c["rule"]};
  padding: 5px 0;
}}
.toc-table td:last-child {{
  text-align: right;
  width: 0.7in;
}}
a {{ color: {c["blue"]}; text-decoration: none; }}
hr {{
  border: 0;
  border-top: 1px solid {c["rule"]};
  margin: 0.2in 0;
}}
.callout {{
  background: {c["callout_bg"]};
  border-left: 3pt solid {c["orange"]};
  border-radius: 0 {RADIUS_PT}pt {RADIUS_PT}pt 0;
  margin: {SPACE_PT[1] - 2}pt 0 {SPACE_PT[1]}pt;
  padding: {SPACE_PT[0] + 2}pt {SPACE_PT[2] - 2}pt;
  page-break-inside: avoid;
  break-inside: avoid;
}}
/* Consecutive cards (payment terms, then ongoing support) stack as one panel split by a white hairline: no gap and
   tighter inner padding where they meet, so the glance page keeps its one-page fit with two cards. */
.callout:has(+ .callout) {{
  border-bottom-right-radius: 0;
  margin-bottom: 0;
  padding-bottom: {SPACE_PT[0]}pt;
}}
.callout + .callout {{
  border-top: 1pt solid {c["white"]};
  border-top-right-radius: 0;
  margin-top: 0;
  padding-top: {SPACE_PT[0]}pt;
}}
.callout .callout-label {{
  color: {c["navy"]};
  display: block;
  font-family: {font_stack("display")};
  font-size: 14pt;
  line-height: 1.0;
  margin: 0 0 1pt;
}}
.callout p {{
  font-size: {TYPE["dense"].size_pt}pt;
  line-height: {TYPE["dense"].line_height};
  margin: 0;
}}
.tiles {{
  display: flex;
  gap: {SPACE_PT[1]}pt;
  margin: {SPACE_PT[0]}pt 0 {SPACE_PT[1]}pt;
}}
.tile {{
  border: 1pt solid {c["blue"]};
  border-radius: {RADIUS_PT}pt;
  flex: 1 1 0;
  min-width: 0;
  padding: {SPACE_PT[0]}pt {SPACE_PT[1]}pt;
  text-align: center;
}}
/* glance_tiles always puts Total price first. Reserve the whole currency string plus
   padding, including while the browser is using a wider fallback font. */
.tiles > .tile:first-child {{ min-width: max-content; }}
.tile .tile-value {{
  color: {c["blue"]};
  font-family: {font_stack("display")};
  font-size: 20pt;
  line-height: 1.0;
}}
/* A long value (the engine Team tile, "6 specialists at 34 hours/week") sets smaller in a wider tile instead of
   wrapping to three lines in a quarter of the row. */
.tile:has(.tile-value.long) {{ flex-grow: {TILE_LONG_WEIGHT}; }}
.tile .tile-value.long {{
  font-size: 15pt;
  line-height: 1.1;
  padding-top: 2pt;
}}
.tile .tile-label {{
  color: {c["ink_soft"]};
  font-size: {TYPE["small"].size_pt}pt;
  letter-spacing: 0.06em;
  text-transform: uppercase;
}}
section figure figcaption.numbered, figcaption.numbered {{
  color: {c["grey"]};
  font-size: {TYPE["small"].size_pt}pt;
  font-style: italic;
}}
.eyebrow {{
  color: {c["blue"]};
  {_type_css("eyebrow")}
  margin: 0;
}}
.brand-line {{
  color: {c["navy"]};
  font-family: {font_stack("display")};
  font-size: 30pt;
  line-height: 1.1;
  text-align: center;
  margin-top: 0.15in;
}}
.logo {{
  display: block;
  height: auto;
  margin: 0.16in auto 0.28in;
  max-width: 5.2in;
}}
.client-logo {{
  display: block;
  height: auto;
  margin: 0 auto 0.16in;
  max-height: 1.1in;
  max-width: 3.25in;
  object-fit: contain;
}}
.page-break {{
  break-before: page;
  page-break-before: always;
}}
.proposal-title {{
  color: {c["ink"]};
  {_type_css("title")}
  text-align: center;
  margin-top: 0.2in;
}}
.cover-band {{
  background: {c["navy"]};
  color: {c["white"]};
  margin: 0 0 0.3in;
  min-height: 3.6in;
  padding: 0.5in {PAGE.side_in}in 0.4in;
  text-align: left;
}}
.cover-band h1 {{
  border-bottom: 0;
  color: {c["white"]};
  text-align: left;
  {_type_css("title")}
  margin: 0.1in 0 0.08in;
}}
.cover-band h1.title-long {{ font-size: 28pt; }}
.cover-band h1.title-xlong {{ font-size: 22pt; }}
.cover-band h1.title-fit-24 {{ font-size: 24pt; }}
.cover-band h1.title-fit-20 {{ font-size: 20pt; }}
.cover-band h1.title-fit-18 {{ font-size: 18pt; }}
.cover-band img.logo {{
  display: block;
  width: 3.2in;
  max-width: none;
  margin: 0 0 0.7in 0;
}}
.cover-band .cover-sub {{
  font-size: 13pt;
  color: {_rgba(c["white"], 0.78)};
  margin-top: 6pt;
}}
.cover-band.with-art {{ min-height: 2.6in; }}
.cover-body, .cover-foot {{ margin-left: {PAGE.side_in}in; margin-right: {PAGE.side_in}in; }}
.cover-band.with-art img.logo {{ width: 2.4in; margin-bottom: 0.3in; }}
.cover-band .accent {{
  background: {c["orange"]};
  display: block;
  height: 3pt;
  margin: 6pt 0 10pt;
  width: 40pt;
}}
.cover-foot {{
  border-top: 1pt solid {c["blue"]};
  color: {c["grey"]};
  display: flex;
  font-size: {TYPE["small"].size_pt}pt;
  justify-content: space-between;
  /* Keep the cover footer in the remaining first-page space when a long title, cover art and client logo are all present.
     At 0.3in Chromium moved this whole unbreakable flex row to an otherwise blank page 2. */
  margin-top: 0.08in;
  padding-top: 4pt;
}}
.cover {{
  text-align: center;
  page-break-after: always;
}}
.cover h1 {{
  margin-top: 0.22in;
}}
.cover p {{
  margin-bottom: 0.08in;
}}
.cover-prepared {{
  font-weight: 700;
  margin: 0.2in 0 0.16in;
}}
.cover-contact {{
  margin: 0 0 0.02in;
}}
.cover-url {{
  margin: 0.16in 0 0.18in;
}}
.signature-block {{
  margin-top: 0.18in;
}}
.signature-block p {{
  margin: 0 0 0.025in;
}}
.signature-block .signature-spacer {{
  height: 0.13in;
}}
.version-history {{
  page-break-after: always;
}}
.toc {{
  page-break-after: auto;
}}
.section {{
  break-before: page;
  page-break-before: always;
}}
.section.compact {{
  break-before: auto;
  page-break-before: auto;
  margin-top: 0.16in;
}}
.section h1 {{
  margin-top: 0;
  /* Teko's tall parentheses extend above its line box. Keep their ink inside a new page's body clip. These exact
     CSS-pixel values (2px + 2px) preserve the original 3pt total without fractional layout-unit rounding. */
  padding-top: 1.5pt;
  padding-bottom: 1.5pt;
}}
.section.glance table {{
  margin: 0.04in 0 0.1in;
}}
.section.glance th, .section.glance td {{
  padding: 3pt 6pt;
}}
.section.glance p {{
  margin-bottom: {SPACE_PT[0] + 2}pt;
}}
.section.glance ul {{
  margin-bottom: {SPACE_PT[0]}pt;
}}
.section.glance li {{
  margin-bottom: 2pt;
}}
.section.appendices h2 {{
  break-after: avoid;
  page-break-after: avoid;
}}
.msa {{
  break-before: page;
  page-break-before: always;
  {_type_css("legal")}
}}
.msa h1 {{
  border-bottom: 0;
  font-size: 16pt;
}}
"""


def preview_css() -> str:
    """The preview's page frame (print_css with preview=True)."""
    return f"""
html {{
  background: {COLORS["zebra"]};
}}
body {{
  background: {COLORS["white"]};
  box-shadow: 0 18px 48px {_rgba(COLORS["navy"], 0.18)};
  margin: 24px auto;
  max-width: 8.5in;
  min-height: 11in;
  padding: {PAGE.top_in}in {PAGE.side_in}in {PAGE.bottom_in}in;
}}
.cover, .version-history, .section, .msa {{
  border-top: 1px solid {COLORS["rule"]};
  margin-top: 0.32in;
  padding-top: 0.22in;
}}
.cover {{
  border-top: 0;
  margin-top: 0;
  padding-top: 0;
}}
.cover-band {{ margin: -{PAGE.top_in}in -{PAGE.side_in}in 0.3in; }}
.cover-body, .cover-foot {{ margin-left: 0; margin-right: 0; }}
/* The preview iframe can be narrower than a printed sheet. */
@media screen and (max-width: 759px) {{
  .tiles {{ display: grid; grid-template-columns: repeat(2, 1fr); }}
}}
@media screen and (max-width: 539px) {{
  .tiles {{ grid-template-columns: 1fr; }}
}}
.preview-band {{
  border-bottom: 0.75pt solid {COLORS["navy"]};
  color: {COLORS["grey"]};
  display: flex;
  font-size: {TYPE["small"].size_pt}pt;
  justify-content: space-between;
  margin-bottom: 0.2in;
  padding-bottom: 4pt;
}}
"""


def print_css(
    *,
    preview: bool,
    charts: bool,
    visuals: bool,
    header_left: str,
    header_right: str,
    footer_left: str,
    fonts: str,
) -> str:
    """The full stylesheet for the print HTML (and the preview, with ``preview=True``)."""
    parts = [fonts, _root_css(), _page_css(header_left, header_right, footer_left), _component_css(), break_rules_css(), layout_css()]
    if charts:
        parts += [CHART_FIGURE_CSS, TOKEN_CHART_CSS]
    if visuals:
        parts.append(VISUAL_CSS)
    if preview:
        parts.append(preview_css())
    return "".join(parts)
