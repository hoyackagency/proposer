"""Visuals in the preview, the PDF and the markdown export; nothing changes without approved visuals."""

import re
import shutil
import tempfile
from pathlib import Path

import pytest
from pypdf import PdfReader

import app.services.document_service as docs
from app.core.config import get_settings
from app.services.charts import render as chart_render
from app.services.visuals import placement, service, storage
from tests.visual_fixtures import add_candidate, place_all, visual_db  # noqa: F401

needs_chromium = pytest.mark.skipif(chart_render.find_chromium() is None, reason="no Chromium")


def test_preview_places_the_cover_banners_and_concepts(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    html = docs.render_preview_html(s, p.id)
    assert html.count('<img class="cover-art"') == 1
    assert html.count('<figure class="visual visual-banner">') == 3
    assert html.count('<figure class="visual visual-concept">') == 2
    for heading in ("Overview &amp; Objectives", "Issues You Face", "Solutions That Define Success"):
        assert re.search(rf"<h1><span class=\"num\">\d+</span>{heading}</h1>\s*<figure class=\"visual visual-banner\">", html)
    assert re.search(r'<figcaption class="numbered"><span class="fig-num">Figure \d+\.1</span> — Concept: Caption for concept_1</figcaption>', html)
    assert 'alt="Caption for concept_2"' in html
    assert ".cover-band.with-art" in html and '<div class="cover-band with-art">' in html and "data:image/jpeg;base64," in html
    assert "visual:" not in html
    assert "<figure" not in html.split("Master Services Agreement")[-1]


def test_switch_off_restores_the_original_output(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    before = docs.render_preview_html(s, p.id)
    place_all(s, p)
    assert docs.render_preview_html(s, p.id) != before
    p.include_visuals = False
    s.add(p)
    s.commit()
    assert docs.render_preview_html(s, p.id) == before


def test_pending_slots_are_reported_not_placed(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    add_candidate(s, p.id, "cover")
    service.pick(s, p, "banner_issues", add_candidate(s, p.id, "banner_issues").id)
    visuals = placement.for_export(s, p, docs.latest_proposal_draft(s, p.id))
    assert visuals.pending == ["cover"] and list(visuals.placed) == ["banner_issues"]


def test_missing_print_file_is_skipped(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    cover = service.slot_rows(s, p.id)["cover"]
    storage.file_path(p.id, f"{cover.approved_candidate_id}.print.jpg").unlink()
    html = docs.render_preview_html(s, p.id)
    assert 'class="cover-art"' not in html and html.count('<figure class="visual visual-banner">') == 3


def test_relative_assets_dir_still_embeds_the_images(visual_db, monkeypatch) -> None:
    """client_assets_dir defaults to a relative path; placed images must still embed, not leave empty <img> tags."""
    s, p = visual_db.session, visual_db.proposal
    monkeypatch.chdir(visual_db.tmp_path)
    monkeypatch.setattr(get_settings(), "client_assets_dir", "assets")
    place_all(s, p)
    html = docs.render_preview_html(s, p.id)
    assert '<img class="cover-art" src="data:image/jpeg;base64,' in html
    assert html.count('<figure class="visual visual-banner"><img src="data:image/jpeg;base64,') == 3
    assert html.count('<figure class="visual visual-concept"><img src="data:image/jpeg;base64,') == 2
    assert ".print.jpg" not in html


def test_markdown_export_has_concept_lines_only(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    record = docs.generate_markdown(s, p.id, force=True, output_dir=visual_db.tmp_path / "md")
    text = (visual_db.tmp_path / "md" / record.storage_key).read_text(encoding="utf-8")
    assert re.findall(r"^\*Concept: (.+)\*$", text, re.M) == ["Caption for concept_1", "Caption for concept_2"]
    assert "visual:" not in text and "cover-art" not in text and ".print.jpg" not in text


def test_upwork_safe_scrubs_captions(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    service.update_slot(s, p, "concept_1", caption="Call 210-555-0100 for the pilot")
    p.upwork_safe = True
    s.add(p)
    s.commit()
    assert "210-555-0100" not in docs.render_preview_html(s, p.id)


def test_non_standard_drafts_never_get_visuals(visual_db, monkeypatch) -> None:
    import app.services.engine_pricing as engine_pricing

    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    monkeypatch.setattr(engine_pricing, "standard_template", lambda *a: False)
    html = docs.render_preview_html(s, p.id)
    assert "visual" not in html and "cover-art" not in html


def test_page_units_count_visual_markers() -> None:
    plain = docs._estimate_print_units("Solutions That Define Success", "text")
    with_visuals = docs._estimate_print_units(
        "Solutions That Define Success",
        "<!-- visual:banner_solutions -->\n\ntext\n\n<!-- visual:concept_1 -->\n\n<!-- visual:concept_2 -->")
    assert with_visuals - plain >= 650 + 1450 + 1450


@needs_chromium
def test_cover_stays_on_one_page(visual_db, monkeypatch) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    # Host snap Chromium cannot read /tmp, so render under the backend directory.
    out = Path(tempfile.mkdtemp(prefix=".ws5-pdf-", dir=Path(__file__).resolve().parents[1]))
    try:
        record = docs.generate_pdf(s, p.id, force=True, output_dir=out)
        pages = [page.extract_text() or "" for page in PdfReader(out / record.storage_key).pages]
        # The whole cover (title through "Prepared by") is page 1, and the Table of Contents starts page 2.
        assert "LMI AUTOMATION" in pages[0].upper() and "Prepared by" in pages[0]  # the band sets the title in capitals
        assert "Prepared by" not in pages[1] and "Table of Contents" not in pages[0]
        assert "Table of Contents" in pages[1]
    finally:
        shutil.rmtree(out, ignore_errors=True)
