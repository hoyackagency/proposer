import re
import zipfile
from pathlib import Path

import pytest
from PIL import Image

import app.services.document_service as docs
from app.services import engine_pricing_render as pricing_render
from app.services.charts import data, render
from app.services.engine_pricing import bind_gov, bind_standard
from tests.engine_run_fixtures import offer_view, view_from
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_charts_render import needs_chromium
from tests.test_engine_pricing_gov import generate, seed, session  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401
from tests.test_story_point_engine import story_input
from tests.test_story_point_offer import adopt_story_run


@pytest.fixture(scope="module")
def story_view():
    return view_from(story_input(), "R2@30")


def test_story_point_spec_uses_the_offers_client_blocks(story_view) -> None:
    spec = data.story_points_spec(story_view)

    assert spec["kind"] == "story_points"
    assert [(block["id"], block["story_points"], block["hours"]) for block in spec["blocks"]] == [
        ("BLOCK-A", 15.0, 60.0), ("BLOCK-B", 10.0, 60.0), ("BLOCK-C", 5.0, 40.0)
    ]
    assert [block["label"] for block in spec["blocks"]] == [
        "BLOCK-A Coherent outcome A", "BLOCK-B Coherent outcome B", "BLOCK-C Coherent outcome C"
    ]
    assert [block["story_points_label"] for block in spec["blocks"]] == ["15 SP", "10 SP", "5 SP"]
    assert [block["hours_label"] for block in spec["blocks"]] == ["60 h", "60 h", "40 h"]
    assert "BLOCK-A: 15 SP, 60 h" in spec["alt"]


def test_story_chart_is_not_available_to_legacy_offers() -> None:
    legacy = offer_view()
    with pytest.raises(data.ChartOmitted, match="only story-point offers"):
        data.story_points_spec(legacy)
    assert data.engine_kinds_for(legacy) == data.ENGINE_KINDS
    assert data.ENGINE_KINDS == ("heatmap", "timeline", "cone")


def test_story_offer_adds_chart_without_changing_legacy_chart_set(story_view) -> None:
    assert data.engine_kinds_for(story_view) == ("heatmap", "timeline", "cone", "story_points")
    assert "story_points" not in data.ENGINE_KINDS


def test_story_offer_without_blocks_omits_chart(story_view) -> None:
    view = story_view.model_copy(update={"delivery_blocks": None})
    with pytest.raises(data.ChartOmitted, match="no delivery blocks"):
        data.story_points_spec(view)


def test_standard_and_gov_pricing_place_story_marker(story_view) -> None:
    marker = pricing_render.chart_marker("story_points")
    standard = pricing_render.standard_pricing(story_view, {}, "", charts=("story_points",))
    gov = pricing_render.gov_content(story_view, "", charts=("story_points",))

    assert marker in standard and marker in gov
    assert standard.index(marker) > standard.index("| Milestone | Scope | Hours | Amount |")
    assert gov.index(marker) < gov.index("| Pricing Summary | Detail |")
    assert marker not in pricing_render.standard_pricing(offer_view(), {}, "", charts=())


@needs_chromium
def test_story_point_chart_renders_svg_and_png_with_block_values(story_view) -> None:
    spec = data.story_points_spec(story_view)
    image = render.render_chart(spec, cache_dir=Path.home() / ".cache" / "proposer-chart-tests" / "story-points")

    assert image.svg.startswith("<svg") and image.svg.rstrip().endswith("</svg>")
    assert Image.open(image.png_path).size == (1248, 2 * spec["height"])
    assert image.svg.count('class="bar story-points"') == 3
    assert image.svg.count('class="bar hours"') == 3
    for text in ("BLOCK-A Coherent outcome A", "BLOCK-B Coherent outcome B", "BLOCK-C Coherent outcome C",
                 "15 SP", "10 SP", "5 SP", "60 h", "40 h", "Story points", "Hours"):
        assert f">{text}</text>" in image.svg
    assert not re.search(r"font-size:\s*[0-9](?:\.\d+)?px", image.svg)


def test_standard_story_documents_include_chart_in_markdown_docx_and_pdf_preview(offered, fake_render) -> None:
    session, proposal, _, tmp_path = offered
    adopt_story_run(session, proposal)
    draft = bind_standard(session, proposal, docs.latest_proposal_draft(session, proposal.id), charts=True)

    assert set(draft.engine_charts["images"]) == {"heatmap", "timeline", "cone", "story_points"}
    assert pricing_render.chart_marker("story_points") in draft.pricing

    record = docs.generate_markdown(session, proposal.id, force=True, output_dir=tmp_path / "md")
    markdown = (tmp_path / "md" / record.storage_key).read_text(encoding="utf-8")
    assert "*Figure: Story points and hours by delivery block. BLOCK-A: 15 SP, 60 h;" in markdown
    assert "chart:story_points" not in markdown

    record = docs.generate_docx(session, proposal.id, force=True, output_dir=tmp_path / "docx")
    xml = zipfile.ZipFile(tmp_path / "docx" / record.storage_key).read("word/document.xml").decode()
    assert 'descr="BLOCK-A: 15 SP, 60 h;' in xml
    assert "chart:story_points" not in xml

    html = docs.render_preview_html(session, proposal.id)
    assert '<svg class="story_points">' in html
    assert "chart:story_points" not in html


@needs_chromium
def test_standard_story_pdf_inlines_the_chart(offered, fake_render) -> None:
    session, proposal, _, _ = offered
    adopt_story_run(session, proposal)
    printed = []
    output = Path.home() / ".cache" / "proposer-chart-tests" / f"story-pdf-{proposal.id}"
    record = docs.generate_pdf(session, proposal.id, force=True, output_dir=output, capture_print=printed.append)

    assert (output / record.storage_key).exists()
    assert len(printed) == 1 and '<svg class="story_points">' in printed[0]
    assert "chart:story_points" not in printed[0]


def test_gov_story_documents_include_chart_in_markdown_docx_and_pdf_preview(session, fake_render, tmp_path) -> None:
    proposal = seed(session, context=False)
    _, original = generate(session, proposal)
    adopt_story_run(session, proposal)
    draft = bind_gov(session, proposal, original, charts=True)

    assert set(draft.engine_charts["images"]) == {"heatmap", "timeline", "cone", "story_points"}
    content = next(section for section in draft.sections if section.id == "price_cost").content
    assert pricing_render.chart_marker("story_points") in content

    record = docs.generate_markdown(session, proposal.id, force=True, output_dir=tmp_path / "gov-md")
    markdown = (tmp_path / "gov-md" / record.storage_key).read_text(encoding="utf-8")
    assert "*Figure: Story points and hours by delivery block. BLOCK-A: 15 SP, 60 h;" in markdown
    assert "chart:story_points" not in markdown

    record = docs.generate_docx(session, proposal.id, force=True, output_dir=tmp_path / "gov-docx")
    xml = zipfile.ZipFile(tmp_path / "gov-docx" / record.storage_key).read("word/document.xml").decode()
    assert 'descr="BLOCK-A: 15 SP, 60 h;' in xml

    html = docs.render_preview_html(session, proposal.id)
    assert '<svg class="story_points">' in html
    assert "chart:story_points" not in html


def test_legacy_document_chart_set_remains_unchanged(offered, fake_render) -> None:
    session, proposal, _, _ = offered
    draft = bind_standard(session, proposal, docs.latest_proposal_draft(session, proposal.id), charts=True)

    assert set(draft.engine_charts["images"]) == {"heatmap", "timeline", "cone"}
    assert "story_points" not in draft.pricing
