"""Measure kit tables with the export's fonts, CSS and column width before choosing a figure.

One DOM render measures all options, without adding a paginated PDF render. A
failed measurement omits tables from this export; it never falls back to counting
rows, which cannot account for wrapped cells. No measurement survives the export.
"""

import html
import json
import math
import re
from pathlib import Path
from uuid import uuid4

from app.services import design_tokens
from app.services.charts import render
from app.services.charts.data import ChartOmitted
from app.services.layout.registry import PAGE_BODY_PX


def measure_tables(figures: dict[str, str], directory: Path) -> dict[str, float]:
    if not figures:
        return {}
    css = design_tokens.print_css(preview=False, charts=True, visuals=False, header_left="", header_right="",
                                  footer_left="", fonts=design_tokens.font_face_css("data"))
    width = 8.5 - 2 * design_tokens.PAGE.side_in
    css += f"body {{ width: {width}in; }} .section {{ break-before: auto; }}"
    bodies = "".join(f'<section class="section" data-table-measure="{i}">{body}</section>'
                     for i, body in enumerate(figures.values()))
    script = """(async () => {
      await Promise.all(['400 12px "Open Sans"', 'italic 400 12px "Open Sans"', '700 12px "Open Sans"']
        .map(font => document.fonts.load(font)));
      await document.fonts.ready;
      const heights = Array.from(document.querySelectorAll('[data-table-measure] figure'), figure => {
        const style = getComputedStyle(figure);
        return figure.getBoundingClientRect().height + parseFloat(style.marginTop) + parseFloat(style.marginBottom);
      });
      const result = document.createElement('pre'); result.id = 'table-measure-result';
      result.textContent = JSON.stringify(heights); document.body.append(result);
    })();"""
    page = directory.absolute() / f".table-measure-{uuid4().hex}.html"
    try:
        page.write_text(f"<!doctype html><html><head><meta charset='utf-8'><style>{css}</style></head>"
                        f"<body>{bodies}<script>{script}</script></body></html>", encoding="utf-8")
        dom = render._chromium(["--dump-dom", page.as_uri()]).stdout.decode("utf-8", "replace")
        match = re.search(r'<pre id="table-measure-result">([^<]+)</pre>', dom)
        if match is None:
            return {}
        values = json.loads(html.unescape(match.group(1)))
        if not isinstance(values, list) or len(values) != len(figures):
            return {}
        return {key: value / PAGE_BODY_PX for key, value in zip(figures, values, strict=True)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0}
    except (ChartOmitted, OSError, ValueError, TypeError):
        return {}
    finally:
        page.unlink(missing_ok=True)
