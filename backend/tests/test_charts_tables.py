# backend/tests/test_charts_tables.py
"""Task 7: the catalog's table kinds render with the design system's table styles, escaped, numbered like chart figures."""

import pytest

from app.services.charts import tables
from app.services.export_check import extract

ROWS = [{"what": "Discovery <b>report</b>", "by_when": "Week 3", "milestone": "M1 Discovery"},
        {"what": "Pilot live for one crew", "by_when": "Week 9", "milestone": "M2 Build"}]


def test_table_figure_html_uses_design_classes_and_escapes() -> None:
    html = tables.table_figure_html("commitments", ROWS, title="2 commitments, each tied to a milestone", figure="6.1")
    assert html.startswith('<figure class="chart table-figure"><table class="table-figure" aria-label="2 commitments, each tied to a milestone"><thead><tr>'
                           "<th>Commitment</th><th>By when</th><th>Milestone</th></tr></thead><tbody>")
    assert "<td>Discovery &lt;b&gt;report&lt;/b&gt;</td>" in html and "<b>" not in html
    # A4: alt text on a table figure, as the <desc> on an SVG — the planner passes the caption; the attribute is escaped like a cell.
    body = tables.table_html("commitments", ROWS, alt='Two commitments & "dates"')
    assert body.startswith('<table class="table-figure" aria-label="Two commitments &amp; &quot;dates&quot;">') and body.endswith("</table>")
    assert html.endswith('<figcaption class="numbered"><span class="fig-num">Figure 6.1</span> — '
                         "2 commitments, each tied to a milestone</figcaption></figure>")
    unnumbered = tables.table_figure_html("commitments", ROWS, title="t & u", figure=None)
    assert "fig-num" not in unnumbered and "<figcaption>t &amp; u</figcaption>" in unnumbered
    grid = tables.table_figure_html("capability_map", [{"capability": "Scheduling", "milestones": ["M1", "M2"]},
                                                       {"capability": "Invoicing", "milestones": ["M2"]}], title="t", figure=None)
    assert "<th>Capability</th><th>M1</th><th>M2</th>" in grid and grid.count('<td class="mark">●</td>') == 3 and grid.count("<td></td>") == 1
    paired = tables.table_figure_html("scope_table", [{"in_scope": "Crew scheduling"}, {"out_of_scope": "Payroll"}], title="t", figure=None)
    assert "<th>In scope</th><th>Out of scope</th>" in paired and "<td>Crew scheduling</td><td></td>" in paired and "<td></td><td>Payroll</td>" in paired
    register = tables.table_figure_html("risk_register", [{"risk": "r", "likelihood": "Low", "impact": "High", "mitigation": "m"}], title="t", figure=None)
    assert "<th>Risk</th><th>Likelihood</th><th>Impact</th><th>Mitigation</th><th>Owner</th>" in register and "<td>r</td><td>Low</td><td>High</td><td>m</td><td></td>" in register
    for kind in ("current_future", "phase_gates", "cadence"):
        assert tables.table_figure_html(kind, [], title="t", figure=None).count("<th>") == {"current_future": 2, "phase_gates": 3, "cadence": 3}[kind]
    with pytest.raises(ValueError):
        tables.table_figure_html("waterfall", ROWS, title="t", figure=None)
    # Like a chart figure, the table is figure furniture: the export checks never read its cells (extract.py:113-116); the
    # kit acceptance (Task 8) and the placement guard (Task 9) check its text instead.
    text = "\n".join(s.text for s in extract.from_print_html("<h1>Executive Summary</h1>" + html + "<p>After</p>").sections)
    assert "Discovery" not in text and "After" in text
