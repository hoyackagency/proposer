import json

import app.services.document_service as docs
from app.services import charts
from app.services.export_check import extract
from app.services.export_check.checks import REGISTRY
from app.services.export_check.model import ExportFacts, ExportText, Section
from app.services.export_check.runner import run
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401

LEAKY = ("stray_dollars", "total_mismatch", "internal_leak", "raw_markdown", "placeholder")


def _ids(record) -> list[str]:
    return [f["id"] for f in json.loads(record.check_report_json)["findings"]]


def test_chart_missing_warns() -> None:
    assert REGISTRY["chart_missing"].default == "warn"
    report = run(ExportText(sections=[Section(heading="Pricing", top="Pricing", text="x")]),
                 ExportFacts(format="md", chart_omissions=[("heatmap", "only one team size is available")]))
    assert [f.id for f in report.findings] == ["chart_missing"]
    assert report.findings[0].message == 'The graph "Team size and finish" was left out: only one team size is available'
    assert not report.blocking


def test_failed_render_exports_cleanly_with_a_warning(offered, monkeypatch) -> None:
    s, proposal, run_, tmp_path = offered
    monkeypatch.setattr(charts.render, "render_chart", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    record = docs.generate_markdown(s, proposal.id, output_dir=tmp_path / "out")
    assert "chart:" not in open(tmp_path / "out" / record.storage_key, encoding="utf-8").read()
    assert _ids(record).count("chart_missing") == 4  # heatmap, timeline, cone and the WS12 investment chart


def test_successful_charts_raise_no_chart_missing(offered, fake_render) -> None:
    s, proposal, run_, tmp_path = offered
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "out")
    assert "chart_missing" not in _ids(record)


def test_chart_labels_never_reach_the_checks_markdown(offered, fake_render) -> None:
    s, proposal, run_, tmp_path = offered
    record = docs.generate_markdown(s, proposal.id, output_dir=tmp_path / "out")
    text = open(tmp_path / "out" / record.storage_key, encoding="utf-8").read()
    assert "*Figure:" in text
    assert not [i for i in _ids(record) if i in LEAKY]
    extracted = extract.from_markdown(text.replace("*Figure:", "<!-- chart:heatmap -->\n*Figure:", 1))
    joined = "\n".join(sec.text for sec in extracted.sections)
    assert "chart:" not in joined and "Figure:" not in joined
    priced = "*Figure: Offer. Our offer ($708,122.80) costs $9,999,999.*"
    assert "$" not in "\n".join(sec.text for sec in extract.from_markdown("# T\n\nBody.\n\n" + priced + "\n").sections)


def test_chart_labels_never_reach_the_checks_docx(offered, fake_render) -> None:
    s, proposal, run_, tmp_path = offered
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / "out")
    assert not [i for i in _ids(record) if i in LEAKY]
    assert "$12,345" not in "\n".join(sec.text for sec in extract.from_docx(tmp_path / "out" / record.storage_key).sections)


def test_chart_labels_never_reach_the_checks_print_html(offered, fake_render) -> None:
    s, proposal, run_, tmp_path = offered
    html = docs.render_preview_html(s, proposal.id)
    assert "$12,345" in html and html.count('<figure class="chart">') == 4  # WS12: + investment on the glance page
    joined = "\n".join(sec.text for sec in extract.from_print_html(html).sections)
    assert "$12,345" not in joined and "40%" not in joined and "<svg" not in joined
    from app.services.export_check.checks import check_stray_dollars
    assert not [h for h in check_stray_dollars(extract.from_print_html(html), ExportFacts(format="pdf")) if "12,345" in h.excerpt + h.message]


def test_html_extraction_unchanged_without_charts() -> None:
    html = "<html><body><h1>Pricing</h1><p>Total $5,000 due.</p><figure><p>Keep $7</p></figure></body></html>"
    text = "\n".join(sec.text for sec in extract.from_print_html(html).sections)
    assert "$5,000" in text and "Keep $7" in text


def test_chart_figure_blocks_are_skipped() -> None:
    html = ('<h1>Pricing</h1><figure class="chart"><svg><text>$9,999</text></svg><figcaption>Fee by team size</figcaption></figure>'
            "<p>After</p>")
    text = "\n".join(sec.text for sec in extract.from_print_html(html).sections)
    assert "$9,999" not in text and "After" in text
