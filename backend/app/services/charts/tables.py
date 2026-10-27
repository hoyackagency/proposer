"""The catalog's table kinds as HTML figures in the design system's own table styles (design §5.4, §5.8). Pure strings, no browser.

A table kind is a `<table class="table-figure">` the print CSS already styles (body `table` / `th` / `td` / zebra rules). Inside a
`<figure class="chart table-figure">` it is figure furniture like a chart: the export checks' HTML extractor skips it (the kit
acceptance and the placement guard check its text instead) and it keeps together across pages. `table_html` is the element alone, which
the layout planner hands to `_parse_markdown` as a section insert; `table_figure_html` is the complete figure for callers that print
outside it."""

import html

# field -> header, in column order; capability_map is a grid and builds its own columns
TABLE_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "scope_table": (("in_scope", "In scope"), ("out_of_scope", "Out of scope")),
    "commitments": (("what", "Commitment"), ("by_when", "By when"), ("milestone", "Milestone")),
    "current_future": (("current", "Current state"), ("future", "Future state")),
    "phase_gates": (("phase", "Phase"), ("exit_criteria", "Exit criteria"), ("decision", "Decision")),
    "cadence": (("meeting", "Meeting"), ("frequency", "Frequency"), ("attendees", "Attendees")),
    "risk_register": (("risk", "Risk"), ("likelihood", "Likelihood"), ("impact", "Impact"), ("mitigation", "Mitigation"), ("owner", "Owner")),
}
MARK = "●"   # U+25CF: a capability delivered in that milestone


def _cell(value) -> str:
    if value is None:
        return ""
    return html.escape("; ".join(str(v) for v in value) if isinstance(value, (list, tuple)) else str(value))


def _grid(rows: list[dict]) -> tuple[list[str], list[list[str]]]:
    """capability_map: one column per distinct milestone id (first seen first), a mark where the capability lands."""
    milestones = list(dict.fromkeys(m for row in rows for m in row.get("milestones") or []))
    body = [[f"<td>{_cell(row.get('capability'))}</td>"] + [f'<td class="mark">{MARK}</td>' if m in (row.get("milestones") or []) else "<td></td>"
                                                       for m in milestones] for row in rows]
    return ["Capability", *milestones], body


def table_html(kind: str, rows: list[dict], *, alt: str) -> str:
    """The `<table>` element alone; `alt` is the figure's alt text (the table's counterpart of an SVG's desc)."""
    if kind == "capability_map":
        headers, body = _grid(rows)
    elif kind in TABLE_COLUMNS:
        columns = TABLE_COLUMNS[kind]
        headers = [header for _, header in columns]
        body = [[f"<td>{_cell(row.get(field))}</td>" for field, _ in columns] for row in rows]
    else:
        raise ValueError(f"no table kind {kind!r}")
    head = "".join(f"<th>{_cell(h)}</th>" for h in headers)
    return (f'<table class="table-figure" aria-label="{html.escape(alt, quote=True)}"><thead><tr>{head}</tr></thead><tbody>'
            + "".join(f"<tr>{''.join(cells)}</tr>" for cells in body) + "</tbody></table>")


def _caption(title: str, figure: str | None) -> str:
    """Mirror of document_service's numbered caption: the figure label only when the caller gives one (this module never computes it)."""
    if figure is None:
        return f"<figcaption>{html.escape(title)}</figcaption>"
    return f'<figcaption class="numbered"><span class="fig-num">Figure {html.escape(figure)}</span> — {html.escape(title)}</figcaption>'


def table_figure_html(kind: str, rows: list[dict], *, title: str, figure: str | None) -> str:
    """The complete `<figure>`: the table (aria-label = the title) and its caption."""
    return f'<figure class="chart table-figure">{table_html(kind, rows, alt=title)}{_caption(title, figure)}</figure>'
