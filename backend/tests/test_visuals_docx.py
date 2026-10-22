"""Visuals in the Word export: six pictures, decorative descriptions, captions, a smaller cover logo."""

import zipfile

from docx import Document as DocxDocument
from docx.shared import Inches

import app.services.document_service as docs
from app.services import docx_theme
from app.services.visuals import placement
from tests.visual_fixtures import place_all, visual_db  # noqa: F401


def _export(env, folder: str):
    record = docs.generate_docx(env.session, env.proposal.id, force=True, output_dir=env.tmp_path / folder)
    return env.tmp_path / folder / record.storage_key


def test_docx_has_six_pictures_with_descriptions(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    on = zipfile.ZipFile(_export(visual_db, "on")).read("word/document.xml").decode()
    p.include_visuals = False
    s.add(p)
    s.commit()
    off = zipfile.ZipFile(_export(visual_db, "off")).read("word/document.xml").decode()
    assert on.count("<pic:pic") - off.count("<pic:pic") == 6
    assert on.count('descr="Decorative illustration"') == 4
    assert on.count('descr="Caption for concept_1"') == 1 and on.count('descr="Caption for concept_2"') == 1
    assert "Concept: Caption for concept_1" in on and "Concept:" not in off


def test_cover_shrinks_the_hoyack_logo_only_with_cover_art(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    # The navy band takes the white-text logo, which sits beside the light one (the band has none without it).
    docs.LOGO_PATH.with_name("logo-dark.png").write_bytes(docs.LOGO_PATH.read_bytes())
    assert DocxDocument(_export(visual_db, "plain")).inline_shapes[0].width == Inches(docx_theme.COVER_LOGO_IN) == Inches(3.0)
    place_all(s, p)
    shapes = DocxDocument(_export(visual_db, "art")).inline_shapes
    assert shapes[0].width == Inches(docx_theme.COVER_LOGO_WITH_ART_IN) == Inches(2.4) and shapes[1].width == Inches(6.5)


def test_banner_headings_keep_with_the_picture(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    document = DocxDocument(_export(visual_db, "keep"))
    headings = {para.text.split("\t")[-1]: para for para in document.paragraphs if para.style.name == "Section Heading"}
    for name in ("Overview & Objectives", "Issues You Face", "Solutions That Define Success"):
        assert headings[name].paragraph_format.keep_with_next is True
    assert headings["Pricing"].paragraph_format.keep_with_next is not True


def test_docx_sections_count_the_visual_markers(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    draft = docs.latest_proposal_draft(s, p.id)
    visuals = docs._export_visuals(s, p, None, draft)
    sections = dict(docs._docx_export_sections(p, [], None, draft, visuals=visuals))
    assert sections["Overview & Objectives"].startswith(placement.marker("banner_overview"))
    assert sections["Solutions That Define Success"].endswith(placement.marker("concept_2"))
    assert dict(docs._docx_export_sections(p, [], None, draft)) != sections


def test_standard_section_body_markdown_headings_become_word_headings(visual_db) -> None:
    import json

    from tests.visual_fixtures import DRAFT, seed_standard

    s = visual_db.session
    draft = DRAFT.model_copy(update={"overview_objectives": "LMI wants follow-up off the CEO's desk.\n\n## Sub point\n\nDetail text."})
    proposal = seed_standard(s, draft=draft)
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=visual_db.tmp_path / "md")
    styles = {p.text: p.style.name for p in DocxDocument(visual_db.tmp_path / "md" / record.storage_key).paragraphs}
    assert styles["Sub point"] == "Heading 2"
    assert not [t for t in styles if t.lstrip().startswith("#")]
    assert "raw_markdown" not in {f["id"] for f in json.loads(record.check_report_json)["findings"]}
