"""WS13 Task 6: the Word export on the design tokens: styles, font substitutes, a native TOC field, the running header
and footer, the cover band, callouts, tiles and numbered captions, with no Chromium pass. Gov keeps the plain theme."""

import hashlib
import re
import zipfile
from datetime import datetime, timezone
from importlib.metadata import version

import pytest
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Inches, Pt
from lxml import etree

import app.services.document_service as docs
from app.services import document_storage, docx_theme
from app.services.design_tokens import HOYACK
from app.services.export_check import extract
from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE as EXECUTIVE_SIGNATURE_BLOCK
from tests.defaults_snapshot_modes import MODES, apply_mode
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_gov import generate, seed, session  # noqa: F401
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401


def _docx(s, proposal, tmp_path):
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / "docx", persist=False)
    return tmp_path / "docx" / record.storage_key


def _xml(path, part: str = "word/document.xml") -> str:
    with zipfile.ZipFile(path) as archive:
        return archive.read(part).decode()


@pytest.fixture
def standard_docx(fake_render, standard_bound):
    s, p, tmp_path = standard_bound
    return _docx(s, p, tmp_path)


def test_docx_never_calls_chromium(fake_render, standard_bound, monkeypatch) -> None:
    s, p, tmp_path = standard_bound

    def chromium(*_args, **_kwargs):
        raise AssertionError("generate_docx printed through Chromium")

    monkeypatch.setattr(docs, "_render_html_to_pdf", chromium)
    assert _docx(s, p, tmp_path).exists()
    assert not hasattr(docs, "_build_toc_pages_from_pdf_layout")


def test_styles_fonts_and_settings(standard_docx) -> None:
    d = Document(standard_docx)
    assert d.styles["Normal"].font.name == "Open Sans" and d.styles["Section Heading"].font.name == "Teko"
    assert d.styles["Section Heading"].base_style.name == "Heading 1"
    assert docx_theme.TABLE_STYLE in [style.name for style in d.styles]
    fonts = _xml(standard_docx, "word/fontTable.xml")
    assert 'w:name="Teko"' in fonts and 'w:altName w:val="Arial Narrow"' in fonts
    assert 'w:name="Open Sans"' in fonts and 'w:altName w:val="Arial"' in fonts
    settings = _xml(standard_docx, "word/settings.xml")
    assert '<w:updateFields w:val="true"/>' in settings
    # Schema order: updateFields sits before the compatibility block, or Word may call the file corrupt.
    assert settings.index("w:updateFields") < settings.index("<w:compat>")


def test_toc_field_lists_sections_not_msa_articles(standard_docx) -> None:
    xml = _xml(standard_docx)
    assert 'TOC \\t "Section Heading,1" \\h \\z' in xml
    cached = xml[xml.index('fldCharType="separate"'):xml.index('fldCharType="end"')]
    assert "Pricing" in cached and "Master Services Agreement" in cached and "Definitions" not in cached
    entries = [p.text for p in Document(standard_docx).paragraphs if p.style.name == "TOC 1"]
    assert entries[:3] == ["Document Version History", "1\tEngagement at a Glance", "2\tOverview & Objectives"]
    assert entries[-1] == "Master Services Agreement"
    assert not any(re.search(r"\t\d+$", entry) for entry in entries)  # no page numbers are invented


def test_numbered_section_headings_and_msa_articles(fake_render, standard_bound) -> None:
    s, p, tmp_path = standard_bound
    from tests.test_msa_2026 import TEMPLATE

    # The owner's MSA numbers its articles in the heading text ("# **1  Definitions**"); they stay Heading 1.
    (tmp_path / "MSA-2026.md").write_text(TEMPLATE.replace("# **Exhibit A Statement of Work**",
                                                           "# **1  Definitions**\n\nTerms.\n\n# **Exhibit A Statement of Work**"))
    d = Document(_docx(s, p, tmp_path))
    heads = [(p.style.name, p.text) for p in d.paragraphs if p.style.name in ("Section Heading", "Heading 1")]
    assert ("Section Heading", "1\tEngagement at a Glance") in heads
    assert ("Section Heading", "2\tOverview & Objectives") in heads
    assert ("Section Heading", "Master Services Agreement") in heads
    assert ("Section Heading", "Document Version History") in heads
    assert ("Heading 1", "1  Definitions") in heads and ("Heading 1", "Exhibit A Statement of Work") in heads
    msa = heads.index(("Section Heading", "Master Services Agreement"))
    assert all(style == "Heading 1" for style, _ in heads[msa + 1:])
    numbered = [text.split("\t")[0] for style, text in heads if style == "Section Heading" and "\t" in text]
    assert numbered == [str(n) for n in range(1, len(numbered) + 1)]


def test_section_numbers_match_the_print_html(fake_render, standard_bound) -> None:
    s, p, tmp_path = standard_bound
    from tests.test_ws13_tiles import _html

    html = _html(s, p, tmp_path)
    printed = re.findall(r'<h1><span class="num">(\d+)</span> ([^<]+)</h1>', html)
    d = Document(_docx(s, p, tmp_path))
    word = [tuple(p.text.split("\t")) for p in d.paragraphs if p.style.name == "Section Heading" and "\t" in p.text]
    assert word == [(n, docs.html.unescape(t)) for n, t in printed]


def test_header_footer_and_cover(standard_docx) -> None:
    d = Document(standard_docx)
    sec = d.sections[0]
    assert sec.different_first_page_header_footer
    assert sec.header.paragraphs[0].text == "LMI Automation\tConfidential · Prepared for Lighting Maintenance Inc."
    assert sec.footer.paragraphs[0].text.startswith("Hoyack, LLC · Confidential\tPage ")
    footer = _xml(standard_docx, "word/footer2.xml") if "word/footer2.xml" in zipfile.ZipFile(standard_docx).namelist() else ""
    footer = footer or "".join(_xml(standard_docx, name) for name in zipfile.ZipFile(standard_docx).namelist() if name.startswith("word/footer"))
    assert "PAGE" in footer and "NUMPAGES" in footer
    xml = _xml(standard_docx)
    assert 'w:fill="0F1B3D"' in xml  # the band and the table headers
    band = d.tables[0]
    # Upper case is a run property (as CSS text-transform is in the HTML): the text layer reads as the Markdown does.
    assert band.rows[0].cells[0].text.split("\n")[1:] == ["Proposal for", "LMI Automation", "Version 1.0"]
    eyebrow, title = band.rows[0].cells[0].paragraphs[1:3]
    assert eyebrow.runs[0].font.all_caps and title.runs[0].font.all_caps and title.runs[0].font.name == "Teko"
    assert 'w:val="single" w:sz="24"' in eyebrow._p.xml and "F76A0C" in eyebrow._p.xml  # the orange accent
    assert "Prepared for" in [p.text for p in d.paragraphs[:4]]
    foot = d.tables[1].rows[0].cells
    assert [c.text for c in foot] == ["www.hoyack.com", "Confidential · Prepared for Lighting Maintenance Inc."]


def test_cover_and_header_are_upwork_safe(fake_render, standard_bound) -> None:
    s, p, tmp_path = standard_bound
    p.upwork_safe = True
    s.add(p); s.commit()
    d = Document(_docx(s, p, tmp_path))
    text = "\n".join(p.text for p in d.paragraphs) + "\n".join(c.text for t in d.tables[:2] for r in t.rows for c in r.cells)
    assert "hoyack.com" not in text and "118 Broadway" not in text
    assert [c.text for c in d.tables[1].rows[0].cells][0] == ""
    assert "##########" not in text


def test_hoyack_tables_total_row_and_zebra(fake_render, offered) -> None:
    s, p, _run, tmp_path = offered
    d = Document(_docx(s, p, tmp_path))
    priced = [t for t in d.tables if t.style is not None and t.style.name == docx_theme.TABLE_STYLE and t.rows[-1].cells[0].text == "Total"]
    assert priced, "the pricing summary ends with a Total row"
    total = priced[0].rows[-1]
    runs = [run for cell in total.cells for p in cell.paragraphs for run in p.runs]
    assert runs and all(run.bold for run in runs) and runs[0].font.color.rgb == docs.design_tokens.rgb("blue")
    assert 'w:val="single" w:sz="8"' in total.cells[0]._tc.xml and "0F1B3D" in total.cells[0]._tc.xml
    header = priced[0].rows[0]
    assert all(run.font.all_caps and run.bold for cell in header.cells for p in cell.paragraphs for run in p.runs)
    assert 'w:fill="0F1B3D"' in header.cells[0]._tc.xml
    assert header._tr.xpath("./w:trPr/w:tblHeader")
    assert len(priced[0].rows) > 3
    assert 'w:fill="F4F6FC"' in priced[0].rows[2].cells[0]._tc.xml and "F4F6FC" not in priced[0].rows[1].cells[0]._tc.xml


def test_callouts_tiles_and_captions(fake_render, offered) -> None:
    s, p, _run, tmp_path = offered
    path = _docx(s, p, tmp_path)
    xml = _xml(path)
    assert xml.count('w:fill="EEF2FF"') >= 2  # Payment terms on the glance page and in Pricing
    assert "Figure 1.1 — " in xml  # the investment chart on the glance page (section 1)
    d = Document(path)
    callouts = [t for t in d.tables if len(t.rows) == 1 and len(t.columns) == 1 and "EEF2FF" in t.rows[0].cells[0]._tc.xml]
    assert callouts and all(c.rows[0].cells[0].text.startswith(("Payment terms:", "Ongoing support (optional):")) for c in callouts)
    assert 'w:val="single" w:sz="24"' in callouts[0].rows[0].cells[0]._tc.xml  # the 3 pt orange left edge
    tiles = next(t for t in d.tables if len(t.rows) == 1 and len(t.columns) == 4)
    assert [c.text.split("\n")[1] for c in tiles.rows[0].cells] == ["Total price", "Duration", "Team", "Estimated completion"]
    assert all(c.paragraphs[1].runs[0].font.all_caps for c in tiles.rows[0].cells)
    glance = next(p for p in d.paragraphs if p.style.name == "Section Heading" and p.text == "1\tEngagement at a Glance")
    assert glance._p.getnext() is tiles._tbl  # directly under the glance heading
    captions = [p.text for p in d.paragraphs if p.style.name == "Caption"]
    assert captions and all(re.match(r"Figure \d+\.\d+ — ", text) for text in captions)
    pricing = next(p.text.split("\t")[0] for p in d.paragraphs if p.style.name == "Section Heading" and p.text.endswith("\tPricing"))
    assert any(text.startswith(f"Figure {pricing}.1 — ") for text in captions)


def test_msa_keeps_plain_paragraphs(fake_render, offered) -> None:
    s, p, _run, tmp_path = offered
    import app.services.msa_template_service as msa_service

    # The owner's MSA ends with a signature table whose first row names the parties (no column titles).
    template = msa_service.DOCS_DIR / "MSA-2026.md"
    template.write_text(template.read_text() + "\n\n| | Hoyack LLC | Customer |\n| --- | --- | --- |\n| By: | | |\n")
    d = Document(_docx(s, p, tmp_path))
    msa = next(p for p in d.paragraphs if p.style.name == "Section Heading" and p.text == "Master Services Agreement")
    children = list(d.element.body.iterchildren())
    contract = "".join(etree.tostring(child, encoding="unicode") for child in children[children.index(msa._p):])
    assert "Payment terms:" in contract and "EEF2FF" not in contract  # ruling R7: the contract stays plain
    # The contract is set in type.legal: a "Legal" body style (9 pt) and 9 pt list items.
    assert d.styles["Legal"].font.size == Pt(9) and d.styles["Dense"].font.size == Pt(9.5)
    paragraphs = d.paragraphs
    after = paragraphs[next(i for i, x in enumerate(paragraphs) if x._p is msa._p) + 1:]
    body = [x for x in after if x.style.name not in ("Heading 1", "Heading 2", "Heading 3") and x.text.strip()]
    assert body and all(x.style.name in ("Legal", "List Bullet", "List Number") for x in body)
    assert any(x.style.name == "Legal" for x in body)
    assert all(run.font.size == Pt(9) for x in body if x.style.name.startswith("List") for run in x.runs)
    # The signature table has no header row: the table style's first-row look is off, nothing navy.
    signature = next(t for t in d.tables if len(t.rows[0].cells) > 1 and t.rows[0].cells[1].text == "Hoyack LLC")
    look = signature._tbl.tblPr.find(qn("w:tblLook"))
    assert look.get(qn("w:firstRow")) == "0" and "0F1B3D" not in signature._tbl.xml
    assert not signature.rows[0]._tr.xpath("./w:trPr/w:tblHeader")


def test_numeric_columns_are_right_aligned(fake_render, offered) -> None:
    s, p, _run, tmp_path = offered
    d = Document(_docx(s, p, tmp_path))
    pricing = next(t for t in d.tables if [c.text for c in t.rows[0].cells] == ["Milestone", "Scope", "Hours", "Amount"])
    for row in pricing.rows:  # `| --- | --- | ---: | ---: |`
        aligns = [cell.paragraphs[0].alignment for cell in row.cells]
        assert aligns[2] == aligns[3] == WD_ALIGN_PARAGRAPH.RIGHT and aligns[0] is None and aligns[1] is None


def test_dense_sections(fake_render, offered) -> None:
    s, p, _run, tmp_path = offered
    d = Document(_docx(s, p, tmp_path))
    paragraphs = d.paragraphs
    glance = next(i for i, x in enumerate(paragraphs) if x.style.name == "Section Heading" and x.text.endswith("\tEngagement at a Glance"))
    nxt = next(i for i, x in enumerate(paragraphs) if i > glance and x.style.name == "Section Heading")
    summary = next(x for x in paragraphs[glance + 1:nxt] if x.text.strip())
    assert summary.style.name == "Dense"
    scope = next(i for i, x in enumerate(paragraphs) if x.style.name == "Section Heading" and x.text.endswith("\tScope Limitations (Phase 1)"))
    assert paragraphs[scope + 1].style.name == "Dense"
    overview = next(i for i, x in enumerate(paragraphs) if x.style.name == "Section Heading" and x.text.endswith("\tOverview & Objectives"))
    assert next(x for x in paragraphs[overview + 1:] if x.text.strip()).style.name == "Normal"


def test_band_has_no_logo_without_the_dark_one(fake_render, standard_bound, monkeypatch) -> None:
    s, p, tmp_path = standard_bound
    assert not docs.LOGO_PATH.with_name("logo-dark.png").exists() and docs.LOGO_PATH.exists()
    d = Document(_docx(s, p, tmp_path))
    assert not d.tables[0].rows[0].cells[0]._tc.xpath(".//w:drawing")  # no black-text light logo on navy
    (docs.LOGO_PATH.with_name("logo-dark.png")).write_bytes(docs.LOGO_PATH.read_bytes())
    d = Document(_docx(s, p, tmp_path / "dark"))
    assert d.tables[0].rows[0].cells[0]._tc.xpath(".//w:drawing")


def test_extract_sections_match_pdf_sections(standard_docx) -> None:
    tops = [s.top for s in extract.from_docx(standard_docx).sections if s.top not in ("Front matter", "Document Version History")]
    assert tops[:3] == ["Engagement at a Glance", "Overview & Objectives", "Issues You Face"]


# Gov: the plain theme. Hashes taken on BASE 084e66c (before this task) with python-docx 1.2.0, same fixture inputs.
# pyproject pins python-docx==1.2.0, so the hashes are checked unconditionally (an upgrade fails here, never skips).
GOV_DOCUMENT_SHA = "2c0e4a1960aac54d727376e60ed011f8bfe9197bdaf4aee39066eb086f77fdc8"
GOV_STYLES_SHA = "ff6fe2b8a99a02a50e45e23f7f1adf2952483996705b6fd99901caba26e9297b"
GOV_MSA_DOCUMENT_SHA = "f48779e05f04cf2b48fecfe953816316df903d0767e78456b50bfe803e834e8d"

# The Gov cover prints the draft's run date, which the writer stamps from the UTC clock (gov_writer_service:
# datetime.now(timezone.utc)). The hashes above were taken on 2026-10-22, so on any other day they only hold if the
# writer runs on that day: the two tests below freeze its clock there. Nothing else in the hashed parts reads the
# clock (gov_document_service prints draft.cover["date"]).
GOV_HASHES_TAKEN_ON = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)


class _FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return GOV_HASHES_TAKEN_ON.astimezone(tz) if tz is not None else GOV_HASHES_TAKEN_ON.replace(tzinfo=None)


@pytest.fixture
def pinned_day(monkeypatch) -> None:
    from app.services import gov_writer_service

    monkeypatch.setattr(gov_writer_service, "datetime", _FrozenClock)


def _gov_docx(session, proposal):
    generate(session, proposal)
    record = docs.generate_docx(session, proposal.id, force=True)
    return document_storage.resolve(record.storage_key)


@pytest.mark.parametrize("mode", MODES)
def test_gov_docx_is_unchanged(session, pinned_day, mode, monkeypatch) -> None:
    proposal = seed(session)
    apply_mode(session, proposal, mode, monkeypatch)
    path = _gov_docx(session, proposal)
    xml, styles = _xml(path), _xml(path, "word/styles.xml")
    assert "Section Heading" not in xml and 'w:fill="EEF2FF"' in xml and "Teko" not in styles and "Open Sans" not in styles
    assert docx_theme.TABLE_STYLE not in styles and "Figure " not in xml
    assert version("python-docx") == "1.2.0"
    assert hashlib.sha256(xml.encode()).hexdigest() == GOV_DOCUMENT_SHA
    assert hashlib.sha256(styles.encode()).hexdigest() == GOV_STYLES_SHA


@pytest.mark.parametrize("mode", MODES)
def test_gov_docx_with_msa_is_unchanged(session, pinned_day, mode, monkeypatch, tmp_path) -> None:
    from app.services import msa_template_service

    msa = tmp_path / "msa.md"
    msa.write_text("# **Master Services Agreement**\n\n## **1  Definitions**\n\n### 1.1 Terms\n\nBetween Hoyack and "
                   "{{client_legal_name}}.\n\n- Payment terms: net 15.\n\n| A | B |\n| --- | --- |\n| Total | 2 |\n")
    monkeypatch.setattr(msa_template_service, "resolve_msa_path", lambda _filename, _organization=None: msa)
    proposal = seed(session)
    proposal.gov_attach_msa, proposal.msa_template = True, "msa.md"
    session.add(proposal); session.commit()
    apply_mode(session, proposal, mode, monkeypatch)
    xml = _xml(_gov_docx(session, proposal))
    assert "Section Heading" not in xml and "Payment terms: net 15." in xml
    assert hashlib.sha256(xml.encode()).hexdigest() == GOV_MSA_DOCUMENT_SHA


@pytest.mark.parametrize("mode", MODES[1:])
def test_standard_docx_is_unchanged_by_the_snapshot(fake_render, standard_bound, mode, monkeypatch) -> None:
    s, p, tmp_path = standard_bound
    before = _xml(_docx(s, p, tmp_path))  # unstamped
    apply_mode(s, p, mode, monkeypatch)
    assert _xml(_docx(s, p, tmp_path)) == before


def test_declare_fonts_creates_a_missing_font_table(tmp_path) -> None:
    from docx.opc.constants import RELATIONSHIP_TYPE as RT

    from app.services import docx_theme

    doc = Document()
    rid = next(rid for rid, rel in doc.part.rels.items() if rel.reltype == RT.FONT_TABLE)
    doc.part.drop_rel(rid)
    assert RT.FONT_TABLE not in [rel.reltype for rel in doc.part.rels.values()]
    docx_theme.declare_fonts(doc)
    docx_theme.declare_fonts(doc)  # idempotent: one entry per font
    doc.save(tmp_path / "f.docx")
    fonts = _xml(tmp_path / "f.docx", "word/fontTable.xml")
    assert fonts.count('w:name="Teko"') == 1 and fonts.count('w:name="Open Sans"') == 1
    assert "fontTable.xml" in _xml(tmp_path / "f.docx", "word/_rels/document.xml.rels")


def test_long_tile_sets_smaller_in_a_wider_cell(fake_render, offered) -> None:
    """As the print HTML's .tile-value.long: the engine Team tile ("N specialists at H hours/week") sets at 15 pt in a
    cell wider than the others, and the row keeps the text width."""
    s, p, _run, tmp_path = offered
    d = Document(_docx(s, p, tmp_path))
    tiles = next(t for t in d.tables if len(t.rows) == 1 and len(t.columns) == 4)
    cells = tiles.rows[0].cells
    labels = [c.paragraphs[1].text for c in cells]
    team = labels.index("Team")
    assert len(cells[team].paragraphs[0].text) > docs.design_tokens.TILE_LONG_VALUE
    sizes = [c.paragraphs[0].runs[0].font.size.pt for c in cells]
    assert sizes[team] == 15 and all(size == 20 for i, size in enumerate(sizes) if i != team)
    widths = [c.width for c in cells]
    assert all(widths[team] > w for i, w in enumerate(widths) if i != team)
    grid = [int(col.w) for col in tiles._tbl.tblGrid.gridCol_lst]
    assert grid[team] > max(w for i, w in enumerate(grid) if i != team)
    assert abs(sum(widths) - Inches(docx_theme.TEXT_WIDTH_IN)) < Inches(0.01)


def test_every_total_row_is_styled() -> None:
    """Word styles every row whose first cell is exactly "Total", as the print HTML does (not only the last row)."""
    doc = Document()
    docx_theme.apply_styles(doc, HOYACK)
    docs._add_multiline_text(doc, "| Item | Hours |\n| --- | ---: |\n| A | 1 |\n| Total | 1 |\n| B | 2 |\n| Total | 3 |\n"
                                  "| Totals | 4 |\n")
    table = doc.tables[0]
    styled = [i for i, row in enumerate(table.rows)
              if all(run.bold for p in row.cells[0].paragraphs for run in p.runs) and "0F1B3D" in row.cells[0]._tc.xml
              and i > 0]
    assert styled == [2, 4]


def test_section_numbers_match_the_print_html_with_authored_headings(fake_render, standard_bound, monkeypatch) -> None:
    """An authored `# ` line in a draft body is unnumbered in both renderers and shifts no number in either."""
    from tests.test_ws13_print_html import _with_authored_headings
    from tests.test_ws13_tiles import _html

    s, p, tmp_path = standard_bound
    _with_authored_headings(monkeypatch)
    printed = re.findall(r'<h1><span class="num">(\d+)</span> ([^<]+)</h1>', _html(s, p, tmp_path))
    d = Document(_docx(s, p, tmp_path))
    word = [tuple(p.text.split("\t")) for p in d.paragraphs if p.style.name == "Section Heading" and "\t" in p.text]
    assert word == [(n, docs.html.unescape(t)) for n, t in printed]
    assert ("Pricing" in dict((t, n) for n, t in word)) and "Foo" not in [t for _n, t in word]


def test_docx_headings_keep_with_next_and_rows_cant_split(standard_docx) -> None:
    """Word twins of the CSS: every heading style keeps with the next paragraph; no content table row splits."""
    d = Document(standard_docx)
    for name in ("Section Heading", "Heading 1", "Heading 2", "Heading 3"):
        assert d.styles[name].paragraph_format.keep_with_next is True, name
    content = [t for t in d.tables if t.style is not None and t.style.name == docx_theme.TABLE_STYLE]
    assert content and all(row._tr.xpath("./w:trPr/w:cantSplit") for t in content for row in t.rows)


def test_docx_kept_blocks_chain_keep_with_next() -> None:
    """The glance tail and the Executive Summary signature block chain keep_with_next (every paragraph but the last,
    so the block never drags itself onto the next section's page) and keep_together on each paragraph."""
    doc = Document()
    docx_theme.apply_styles(doc, HOYACK)
    docs._add_multiline_text(doc, "Summary.\n\n**Assumptions**\n\n- Rate.\n\n**Out of scope**\n\n- Hosting.\n- Data.\n",
                             bold_labels=True, dense=True)
    texts = [x.text for x in doc.paragraphs]
    start = texts.index("Assumptions")
    tail = doc.paragraphs[start:]
    assert [x.text for x in tail] == ["Assumptions", "Rate.", "Out of scope", "Hosting.", "Data."]
    assert all(x.paragraph_format.keep_with_next for x in tail[:-1]) and tail[-1].paragraph_format.keep_with_next is not True
    assert all(x.paragraph_format.keep_together for x in tail)
    assert doc.paragraphs[start - 1].paragraph_format.keep_with_next is not True  # "Summary." is not part of the tail
    doc = Document()
    docx_theme.apply_styles(doc, HOYACK)
    docs._add_multiline_text(doc, "Thanks.\n\n" + EXECUTIVE_SIGNATURE_BLOCK + "\n")
    texts = [x.text for x in doc.paragraphs]
    block = doc.paragraphs[texts.index("-Brandon Cross"):]
    assert block[-1].text == "https://calendly.com/hoyack" and len(block) == 8
    assert all(x.paragraph_format.keep_with_next for x in block[:-1]) and block[-1].paragraph_format.keep_with_next is not True


def test_docx_msa_signature_and_approval_blocks_chain(fake_render, standard_bound) -> None:
    from tests.test_msa_2026 import TEMPLATE

    s, p, tmp_path = standard_bound
    signatures = ("# **Signatures**\n\nIN WITNESS WHEREOF.\n\n## **Client**\n\nBy: ____\n\nDate: ____\n\n## **Hoyack LLC**\n\n"
                  "By: ____\n\nDate: ____\n\n")
    (tmp_path / "MSA-2026.md").write_text(
        TEMPLATE.replace("# **Exhibit A Statement of Work**", signatures + "# **Exhibit A Statement of Work**")
        + "\n## **Approval**\n\nClient signature: ____ Date: ____\n\nHoyack signature: ____ Date: ____\n")
    paragraphs = Document(_docx(s, p, tmp_path)).paragraphs
    texts = [x.text for x in paragraphs]
    block = paragraphs[texts.index("Signatures"):texts.index("Exhibit A Statement of Work")]
    assert [x.text for x in block] == ["Signatures", "IN WITNESS WHEREOF.", "Client", "By: ____", "Date: ____", "Hoyack LLC", "By: ____", "Date: ____"]
    assert all(x.paragraph_format.keep_with_next for x in block[:-1]) and block[-1].paragraph_format.keep_with_next is not True
    first = texts.index("Approval")
    approval = paragraphs[first:first + 3]
    assert [x.text for x in approval] == ["Approval", "Client signature: ____ Date: ____", "Hoyack signature: ____ Date: ____"]
    assert all(x.paragraph_format.keep_with_next for x in approval[:-1]) and approval[-1].paragraph_format.keep_with_next is not True


def test_docx_approval_and_schedule_intro_keep_with_next(fake_render, standard_bound) -> None:
    """rc.3 §3.6 and §3.7 in Word: the paragraph before the Approval heading keeps with it, and a schedule's intro keeps with
    its table; the block's own last line is left as it was."""
    from tests.test_msa_2026 import TEMPLATE

    s, p, tmp_path = standard_bound
    tail = ("\n### Schedule A-2 — Fees\n\nThe fees below.\n\n| Item | Amount |\n| --- | ---: |\n| Build | $1,000 |\n\n"
            "Closing clause.\n\n## **Approval**\n\nClient signature: ____ Date: ____\n")
    (tmp_path / "MSA-2026.md").write_text(TEMPLATE + tail)
    doc = Document(_docx(s, p, tmp_path))
    paragraphs = doc.paragraphs
    texts = [x.text for x in paragraphs]
    intro = texts.index("The fees below.")
    assert paragraphs[intro].paragraph_format.keep_with_next is True
    approval = texts.index("Approval")
    assert texts[approval - 1] == "Closing clause." and paragraphs[approval - 1].paragraph_format.keep_with_next is True
    assert paragraphs[texts.index("Client signature: ____ Date: ____")].paragraph_format.keep_with_next is not True

    table = next(table for table in doc.tables if [cell.text for cell in table.rows[-1].cells] == ["Build", "$1,000"])
    assert all(paragraph.paragraph_format.keep_with_next is not True
               for cell in table.rows[-1].cells for paragraph in cell.paragraphs)


@pytest.mark.parametrize("extra_spacers", [0, 2])
def test_docx_approval_keeps_the_preceding_table_through_spacers(fake_render, standard_bound, monkeypatch, extra_spacers) -> None:
    """Approval following a table pulls its final content row through every intervening empty paragraph."""
    from tests.test_msa_2026 import TEMPLATE

    s, p, tmp_path = standard_bound
    if extra_spacers:
        gap = docx_theme.gap

        def spaced_gap(doc, points=6):
            paragraph = gap(doc, points)
            for _ in range(extra_spacers):
                doc.add_paragraph()
            return paragraph

        monkeypatch.setattr(docx_theme, "gap", spaced_gap)
    tail = ("\n### Schedule A-2 — Fees\n\nThe fees below.\n\n| Item | Amount |\n| --- | ---: |\n"
            "| Review | $500 |\n| Build | $1,000 |\n\n## **Approval**\n\nClient signature: ____ Date: ____\n")
    (tmp_path / "MSA-2026.md").write_text(TEMPLATE + tail)
    doc = Document(_docx(s, p, tmp_path))
    table = next(table for table in doc.tables if [cell.text for cell in table.rows[-1].cells] == ["Build", "$1,000"])
    assert all(paragraph.paragraph_format.keep_with_next is True
               for cell in table.rows[-1].cells for paragraph in cell.paragraphs)
    assert all(paragraph.paragraph_format.keep_with_next is not True
               for cell in table.rows[-2].cells for paragraph in cell.paragraphs)
    blocks = list(doc.iter_inner_content())
    start = next(i for i, block in enumerate(blocks) if block._element is table._tbl)
    end = next(i for i, block in enumerate(blocks) if getattr(block, "text", None) == "Approval")
    spacers = blocks[start + 1:end]
    assert len(spacers) == 1 + extra_spacers and all(block.text == "" for block in spacers)
    assert all(block.paragraph_format.keep_with_next is True for block in spacers)
    signature = next(paragraph for paragraph in doc.paragraphs if paragraph.text == "Client signature: ____ Date: ____")
    assert signature.paragraph_format.keep_with_next is not True
