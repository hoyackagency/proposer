import re
import zipfile

import pytest

import app.services.design_tokens as dt
import app.services.document_service as docs
from app.services import charts  # noqa: F401
from app.services.charts import render as chart_render
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engine_pricing_gov import generate, offer, seed, session  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401

needs_chromium = pytest.mark.skipif(chart_render.find_chromium() is None, reason="no Chromium")
# A link into the chart cache ("charts/<key>.png"); the logo's absolute path may contain a directory ending in "-charts/".
CHART_LINK = re.compile(r"(?<![\w-])charts/")


def test_markdown_export_has_text_figure_lines(offered, fake_render) -> None:
    s, proposal, run, tmp_path = offered
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "out")
    text = open(tmp_path / "out" / record.storage_key, encoding="utf-8").read()
    assert "chart:" not in text
    assert len(re.findall(r"^\*Figure: .+\*$", text, re.M)) == 4  # three engine charts in Pricing + investment on the glance page
    assert not CHART_LINK.search(text) and "![" not in text and not (tmp_path / "out" / "charts").exists()
    contract = text.split("# **Master Services Agreement**")[1]
    assert "Figure:" not in contract


def test_preview_html_inlines_svg(offered, fake_render) -> None:
    s, proposal, run, tmp_path = offered
    html = docs.render_preview_html(s, proposal.id)
    assert html.count('<figure class="chart">') == 4 and "chart:" not in html  # WS12: + investment on the glance page
    assert "figure.chart" in html  # print CSS for figures
    contract = html.split("Master Services Agreement")[-1]
    assert "<figure" not in contract


def _pictures(s, proposal, out) -> str:
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=out)
    return zipfile.ZipFile(out / record.storage_key).read("word/document.xml").decode()


def test_docx_has_three_pictures_with_descriptions(offered, fake_render) -> None:
    s, proposal, run, out = offered
    with_charts = _pictures(s, proposal, out / "on")
    proposal.include_charts = False
    s.add(proposal); s.commit()
    without = _pictures(s, proposal, out / "off")
    assert with_charts.count("<pic:pic") - without.count("<pic:pic") == 4  # WS12: + investment on the glance page
    assert with_charts.count('descr="Estimated effort') == 1
    assert "chart:" not in with_charts and "chart:" not in without


def test_no_charts_when_switched_off(offered, fake_render) -> None:
    s, proposal, run, tmp_path = offered
    proposal.include_charts = False
    s.add(proposal); s.commit()
    html = docs.render_preview_html(s, proposal.id)
    # The layout rules every print stylesheet carries select figure.chart too, so the chart CSS blocks are what is looked for.
    assert '<figure class="chart">' not in html and dt.CHART_FIGURE_CSS not in html and dt.TOKEN_CHART_CSS not in html


def test_missing_chart_marker_writes_nothing(offered, fake_render, monkeypatch) -> None:
    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(charts.data, "heatmap_spec", lambda *a: (_ for _ in ()).throw(charts.data.ChartOmitted("one size")))
    html = docs.render_preview_html(s, proposal.id)
    assert html.count('<figure class="chart">') == 3  # timeline, cone and the glance page's investment chart
    text = open(tmp_path / "md" / docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "md").storage_key, encoding="utf-8").read()
    assert len(re.findall(r"^\*Figure: ", text, re.M)) == 3 and "chart:" not in text and not CHART_LINK.search(text)


def test_print_html_parser_drops_markers_without_charts() -> None:
    body = docs._parse_markdown("# Pricing\n\nBefore\n\n<!-- chart:cone -->\n\nAfter\n", docs.REPO_ROOT)
    assert "chart" not in body and "<figure" not in body


def test_review_packet_has_no_markers_or_svg(offered, fake_render) -> None:
    from app.services.adversarial.packet import build_packet

    s, proposal, run, tmp_path = offered
    raw = docs.latest_proposal_draft(s, proposal.id).model_dump()
    packet = str(build_packet(s, proposal, raw, "rev"))
    assert "chart:" not in packet and "<svg" not in packet and "<figure" not in packet and not CHART_LINK.search(packet)


def _gov(session):
    proposal = seed(session, context=False)
    generate(session, proposal)
    offer(session, proposal)
    return proposal


def test_gov_preview_has_three_figures(session, fake_render) -> None:
    proposal = _gov(session)
    html = docs.render_preview_html(session, proposal.id)
    assert html.count('<figure class="chart">') == 3 and "chart:" not in html


def test_gov_docx_has_three_more_pictures(session, fake_render, tmp_path) -> None:
    proposal = _gov(session)

    def pictures(out):
        record = docs.generate_docx(session, proposal.id, force=True, output_dir=out)
        return zipfile.ZipFile(out / record.storage_key).read("word/document.xml").decode()

    on = pictures(tmp_path / "on")
    proposal.include_charts = False
    session.add(proposal); session.commit()
    off = pictures(tmp_path / "off")
    assert on.count("<pic:pic") - off.count("<pic:pic") == 3
    assert "chart:" not in on and "chart:" not in off


def test_gov_markdown_has_text_figure_lines(session, fake_render, tmp_path) -> None:
    proposal = _gov(session)
    record = docs.generate_markdown(session, proposal.id, force=True, output_dir=tmp_path / "out")
    text = open(tmp_path / "out" / record.storage_key, encoding="utf-8").read()
    assert "chart:" not in text and not CHART_LINK.search(text) and len(re.findall(r"^\*Figure: .+\*$", text, re.M)) == 3
    assert not (tmp_path / "out" / "charts").exists()


@needs_chromium
def test_gov_pdf_exports_with_charts(session, fake_render) -> None:
    import shutil
    import uuid
    from pathlib import Path

    proposal = _gov(session)
    out = Path.home() / ".cache" / "proposer-chart-tests" / f"gov-pdf-{uuid.uuid4().hex[:8]}"  # snap Chromium cannot write /tmp
    try:
        record = docs.generate_pdf(session, proposal.id, force=True, output_dir=out)
        assert record.storage_key.endswith(".pdf") and (out / record.storage_key).exists()
    finally:
        shutil.rmtree(out, ignore_errors=True)


@pytest.mark.parametrize("safe, expected", [(False, ["Mail brandon@hoyack.com"]), (True, [])])
def test_gov_engine_chart_with_contact_text_is_omitted_when_upwork_safe(session, fake_render, monkeypatch, safe, expected) -> None:
    """P84: Upwork-safe charts omit contacts; ordinary exports retain their text."""
    original = dict(charts.BUILDERS)
    monkeypatch.setitem(charts.BUILDERS, "timeline", lambda view, run, schedule: {**original["timeline"](view, run, schedule), "title": "Mail brandon@hoyack.com"})
    inner = chart_render.render_chart
    proposal = seed(session, context=False)
    proposal.upwork_safe = safe       # before the offer: an Upwork-safe offer is priced with the fee gross-up
    session.add(proposal); session.commit()
    generate(session, proposal)
    offer(session, proposal)
    drawn = []
    monkeypatch.setattr(chart_render, "render_chart", lambda spec, cache_dir=None: drawn.append(spec) or inner(spec, cache_dir))
    docs.render_preview_html(session, proposal.id)
    assert [s["title"] for s in drawn if s["kind"] == "timeline"] == expected
