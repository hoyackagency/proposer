"""Visuals in the preview, the PDF and the markdown export: the cover picture only; nothing changes without approved visuals."""

import json
import re
import shutil
import tempfile
from pathlib import Path

import pytest
from pypdf import PdfReader

import app.services.document_service as docs
from app.core.config import get_settings
from app.models import Client
from app.services.charts import render as chart_render
from app.services.visuals import placement, service, storage
from tests.visual_fixtures import add_candidate, gradient_png, place_all, place_legacy, visual_db  # noqa: F401

needs_chromium = pytest.mark.skipif(chart_render.find_chromium() is None, reason="no Chromium")


def test_preview_places_the_cover_only(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    html = docs.render_preview_html(s, p.id)
    assert html.count('<img class="cover-art"') == 1
    assert '<div class="cover-band with-art">' in html and "data:image/jpeg;base64," in html
    assert '<figure class="visual' not in html and "visual:" not in html
    assert "<figure" not in html.split("Master Services Agreement")[-1]


def test_for_export_places_cover_only_even_with_legacy_picks(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    place_legacy(s, p)  # banners and concepts picked on an older proposal
    visuals = placement.for_export(s, p, docs.latest_proposal_draft(s, p.id))
    assert list(visuals.placed) == ["cover"] and visuals.pending == []
    html = docs.render_preview_html(s, p.id)
    assert html.count('<img class="cover-art"') == 1 and '<div class="cover-band with-art">' in html
    assert '<figure class="visual' not in html and "Concept:" not in html and "visual:" not in html


def test_switch_off_restores_the_original_output(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    before = docs.render_preview_html(s, p.id)
    place_all(s, p)
    assert docs.render_preview_html(s, p.id) != before
    p.include_visuals = False
    s.add(p)
    s.commit()
    assert docs.render_preview_html(s, p.id) == before


def test_pending_cover_is_reported_not_placed(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    add_candidate(s, p.id, "cover")
    visuals = placement.for_export(s, p, docs.latest_proposal_draft(s, p.id))
    assert visuals.pending == ["cover"] and visuals.placed == {}


def test_missing_print_file_is_skipped(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    cover = service.slot_rows(s, p.id)["cover"]
    storage.file_path(p.id, f"{cover.approved_candidate_id}.print.jpg").unlink()
    html = docs.render_preview_html(s, p.id)
    # the stylesheet always carries .cover-band.with-art, so the markup is what shows the art is gone
    assert '<img class="cover-art"' not in html and '<div class="cover-band with-art">' not in html
    assert '<div class="cover-band">' in html


def test_relative_assets_dir_still_embeds_the_images(visual_db, monkeypatch) -> None:
    """client_assets_dir defaults to a relative path; placed images must still embed, not leave empty <img> tags."""
    s, p = visual_db.session, visual_db.proposal
    monkeypatch.chdir(visual_db.tmp_path)
    monkeypatch.setattr(get_settings(), "client_assets_dir", "assets")
    place_all(s, p)
    html = docs.render_preview_html(s, p.id)
    assert '<img class="cover-art" src="data:image/jpeg;base64,' in html
    assert ".print.jpg" not in html


def test_markdown_export_has_no_visual_lines(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    place_legacy(s, p)  # concept captions an older proposal still holds are not exported either
    record = docs.generate_markdown(s, p.id, force=True, output_dir=visual_db.tmp_path / "md")
    text = (visual_db.tmp_path / "md" / record.storage_key).read_text(encoding="utf-8")
    assert re.findall(r"^\*Concept: ", text, re.M) == []
    assert "visual:" not in text and "cover-art" not in text and ".print.jpg" not in text


def test_non_standard_drafts_never_get_visuals(visual_db, monkeypatch) -> None:
    import app.services.engine_pricing as engine_pricing

    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    monkeypatch.setattr(engine_pricing, "standard_template", lambda *a: False)
    html = docs.render_preview_html(s, p.id)
    assert "visual" not in html and "cover-art" not in html


def test_a_file_says_whether_its_cover_is_still_the_picked_one(visual_db) -> None:
    from app.models import ProposalVisualSlot

    s, p = visual_db.session, visual_db.proposal
    old = lambda: service.state(s, p)["file_has_old_cover"]  # noqa: E731

    def pick(candidate=None, skipped=False):
        row = service.slot_rows(s, p.id).get("cover") or ProposalVisualSlot(proposal_id=p.id, slot="cover")
        row.approved_candidate_id, row.skipped = candidate.id if candidate else None, skipped
        s.add(row)
        s.commit()

    first, second = add_candidate(s, p.id), add_candidate(s, p.id)
    assert not old()  # there is no file
    docs.generate_docx(s, p.id, force=True)
    assert not old()
    pick(skipped=True)
    assert not old()  # the file has no cover either
    pick(first)
    assert old()
    docs.generate_docx(s, p.id, force=True)
    assert not old()
    pick(second)
    assert old()
    pick(skipped=True)
    assert old()
    docs.generate_markdown(s, p.id, force=True)  # it has no cover, so it does not say
    assert not old()
    before = docs.generate_docx(s, p.id, force=True)  # a file from the time when this was not kept
    before.check_report_json = json.dumps({key: value for key, value in before.check_report.items() if key != "cover"})
    s.add(before)
    pick(first)
    assert not old()  # the picture is older than the file: it may well be in it
    pick(add_candidate(s, p.id))
    assert old()  # the first cover came after the file


def test_page_units_ignore_visual_markers() -> None:
    """A retired banner or concept marker left in a body weighs nothing for the packer."""
    body = "<!-- visual:banner_solutions -->\n\ntext\n\n<!-- visual:concept_1 -->\n\n<!-- visual:concept_2 -->"
    plain = docs._estimate_print_units("Solutions That Define Success", "text")
    with_visuals = docs._estimate_print_units("Solutions That Define Success", body)
    assert placement.marker_units(body) == 0
    # only the marker lines' own characters are left (the estimate also counts the text of every line)
    assert with_visuals - plain < min(placement.PRINT_UNITS.values())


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


@needs_chromium
def test_long_candidate_title_with_cover_art_does_not_create_blank_page_two(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    p.title = "James Rutland — NetSuite Developer II Software Developer Proposal"
    p.prepared_by = "James Rutland"  # the legacy column: the cover prints the company profile's name, never this one
    client_logo = visual_db.tmp_path / "client-logo.png"
    client_logo.write_bytes(gradient_png(400, 400))
    client = s.get(Client, p.client_id)
    client.logo_path = str(client_logo)
    s.add(client)
    s.add(p)
    s.commit()
    place_all(s, p)
    out = Path(tempfile.mkdtemp(prefix=".cover-spill-pdf-", dir=Path(__file__).resolve().parents[1]))
    try:
        record = docs.generate_pdf(s, p.id, force=True, output_dir=out)
        pages = [page.extract_text() or "" for page in PdfReader(out / record.storage_key).pages]
        assert "Prepared by: Brandon Cross" in pages[0] and "Prepared by: James Rutland" not in pages[0]
        assert "Table of Contents" in pages[1]
    finally:
        shutil.rmtree(out, ignore_errors=True)
