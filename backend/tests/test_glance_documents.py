"""WS12 Task 6: the "Engagement at a Glance" page in markdown, preview/PDF, DOCX and the review packet; the switch; the checks."""

import json
import re
import shutil
import uuid
import zipfile
from pathlib import Path

import pytest
from docx import Document

import app.services.document_service as docs
from app.models import AgentRun, Campaign, Client
from app.services import charts, engagement_binding
from app.services.engagement import GLANCE_HEADING
from app.services.engine_pricing import bind_standard
from app.services.export_check import extract
from app.services.export_check.checks import _glance_totals, check_stray_dollars, check_total_mismatch
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import STANDARD, standard_bound  # noqa: F401
from tests.test_engine_pricing_gov import generate, seed, session  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.visual_fixtures import visual_api, visual_db  # noqa: F401

needs_chromium = pytest.mark.skipif(charts.render.find_chromium() is None, reason="no Chromium")
FIGURE_RE = re.compile(r"^\*Figure: (.+)\*$", re.M)
SUMMARY = "3 milestones, about 240 hours over 12 weeks"


def _markdown(s, proposal, out) -> str:
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=out)
    return open(out / record.storage_key, encoding="utf-8").read()


def _section(markdown: str, heading: str) -> str:
    """The body of one top-level markdown section, up to the next top-level heading."""
    start = markdown.index(f"# {heading}\n")
    end = markdown.find("\n# ", start + 1)
    return markdown[start:end if end >= 0 else None]


def _set(s, proposal, **fields) -> None:
    for key, value in fields.items():
        setattr(proposal, key, value)
    s.add(proposal); s.commit(); s.refresh(proposal)


def test_markdown_section_position(fake_render, standard_bound) -> None:
    s, proposal, tmp_path = standard_bound
    md = _markdown(s, proposal, tmp_path / "md")
    assert md.index("# Document Version History") < md.index(f"# {GLANCE_HEADING}") < md.index("# Overview & Objectives")
    toc = md[md.index("# Table of Contents"):md.index("# Document Version History")]
    assert toc.index("Document Version History") < toc.index(GLANCE_HEADING) < toc.index("Overview & Objectives")
    glance = _section(md, GLANCE_HEADING)
    assert SUMMARY in glance and "| When | Invoice | Amount | Cumulative |" in glance
    assert "Payment terms:" not in glance and "Ongoing support" not in glance
    assert _section(md, "Pricing").count("Payment terms:") == 1 and "Ongoing support (optional)" in _section(md, "Pricing")


def test_markdown_figures(fake_render, standard_bound) -> None:
    s, proposal, tmp_path = standard_bound
    md = _markdown(s, proposal, tmp_path / "md")
    glance, pricing = _section(md, GLANCE_HEADING), _section(md, "Pricing")
    assert len(FIGURE_RE.findall(glance)) == 1 and re.match(r"\d+% of the fee is invoiced at |\d+ payments; the largest, ", FIGURE_RE.findall(glance)[0])
    assert len(FIGURE_RE.findall(pricing)) == 1
    assert len(FIGURE_RE.findall(md)) == 2 and "<!-- chart:" not in md


def test_preview_two_figures(fake_render, standard_bound) -> None:
    s, proposal, _ = standard_bound
    html = docs.render_preview_html(s, proposal.id)
    assert html.count('<figure class="chart"') == 2
    glance = html[html.index('<section class="section glance density-dense">'):html.index("Overview &amp; Objectives</h1>")]
    assert glance.count('<figure class="chart"') == 1 and '<svg class="investment">' in glance
    # The page's bold sub-headings are run-in labels, never 18 pt cover brand lines.
    assert "<p><strong>Out of scope</strong></p>" in glance and "brand-line" not in glance


def _docx_sections(doc) -> list[str]:
    """The numbered sections' heading texts (WS13: "Section Heading" paragraphs read "3<tab>Pricing")."""
    return [p.text.split("\t")[-1] for p in doc.paragraphs if p.style.name == "Section Heading"]


def _docx_toc(doc) -> list[str]:
    """The TOC field's cached entries, without their section numbers (WS13: Word's own TOC, no page numbers)."""
    return [p.text.split("\t")[-1] for p in doc.paragraphs if p.style.name == "TOC 1"]


def _docx_figures(path) -> list[tuple[str, str]]:
    """(top-level heading, picture description) for every picture after the cover, in document order."""
    doc, heading, found = Document(str(path)), "Front matter", []
    for paragraph in doc.paragraphs:
        if paragraph.style.name in ("Heading 1", "Section Heading"):
            heading = paragraph.text.split("\t")[-1]
        for pr in paragraph._p.iter("{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}docPr"):
            if pr.get("descr"):
                found.append((heading, pr.get("descr")))
    return found


def test_docx_two_charts_and_heading(fake_render, standard_bound) -> None:
    s, proposal, tmp_path = standard_bound
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / "docx")
    bound = engagement_binding.bind(s, proposal, bind_standard(s, proposal, docs.latest_proposal_draft(s, proposal.id), charts=True),
                                    charts=True)
    alt = {kind: image.alt for kind, image in bound.engine_charts["images"].items()}
    figures = _docx_figures(tmp_path / "docx" / record.storage_key)
    assert figures == [(GLANCE_HEADING, alt["investment"]), ("Pricing", alt["phases"])]
    doc = Document(tmp_path / "docx" / record.storage_key)
    assert [p.text for p in doc.paragraphs if p.style.name == "Section Heading" and p.text.endswith(GLANCE_HEADING)] == [f"1\t{GLANCE_HEADING}"]
    label = next(p for p in doc.paragraphs if p.text == "Out of scope")  # a bold run, as the print HTML shows it
    assert label.runs and all(run.bold for run in label.runs) and "**" not in label.text
    toc = _docx_toc(doc)
    assert toc.index("Document Version History") + 1 == toc.index(GLANCE_HEADING) < toc.index("Overview & Objectives")
    with zipfile.ZipFile(tmp_path / "docx" / record.storage_key) as archive:
        assert "chart:" not in archive.read("word/document.xml").decode()


@needs_chromium
def test_pdf_toc_lists_glance(fake_render, standard_bound) -> None:
    from pypdf import PdfReader

    s, proposal, _ = standard_bound
    out = Path.home() / ".cache" / "proposer-chart-tests" / f"glance-{uuid.uuid4().hex[:8]}"  # snap Chromium cannot write /tmp
    try:
        record = docs.generate_pdf(s, proposal.id, force=True, output_dir=out)
        pages = [page.extract_text() or "" for page in PdfReader(out / record.storage_key).pages]
        toc_line = next(line for line in pages[1].splitlines() if GLANCE_HEADING in line)
        glance_page = docs._first_heading_page(pages, GLANCE_HEADING)
        assert glance_page is not None and toc_line.strip().endswith(str(glance_page))
        assert docs._first_heading_page(pages, "Overview & Objectives") == glance_page + 1  # the page fits on one page
        # The Word TOC is a native field: Word fills the page numbers on open, so only the entries are pinned (WS13).
        word = docs.generate_docx(s, proposal.id, force=True, output_dir=out)
        toc = _docx_toc(Document(out / word.storage_key))
        assert toc.index(GLANCE_HEADING) + 1 == toc.index("Overview & Objectives")
    finally:
        shutil.rmtree(out, ignore_errors=True)


def test_glance_starts_and_ends_on_page_boundaries(fake_render, standard_bound) -> None:
    s, proposal, tmp_path = standard_bound
    assert docs._section_class(GLANCE_HEADING, False, 3, set()) == "section glance"
    assert docs._section_class(GLANCE_HEADING, False, 3, {GLANCE_HEADING}) == "section glance"
    assert GLANCE_HEADING not in docs.PACKABLE_EXPORT_SECTIONS
    md = _markdown(s, proposal, tmp_path / "md")
    assert "Overview & Objectives" not in docs._compact_headings_for_markdown(md)
    html = docs.render_preview_html(s, proposal.id)
    # The glance page opens its own section, numbered first; Overview opens the next one (not packed onto the glance page).
    assert re.search(r'<section class="section glance density-dense">\n(<div class="preview-band">[^<]*</div>\n)?'
                     r'<div class="keep-with-next">\n<h1><span class="num">1</span> Engagement at a Glance</h1>', html)
    assert re.search(r'<section class="section density-body">\n(<div class="preview-band">[^<]*</div>\n)?'
                     r'<div class="keep-with-next">\n<h1><span class="num">2</span> Overview &amp; Objectives</h1>', html)
    assert ".section {\n  break-before: page;" in html


def test_include_glance_false(fake_render, standard_bound) -> None:
    s, proposal, tmp_path = standard_bound
    _set(s, proposal, include_glance=False)
    md = _markdown(s, proposal, tmp_path / "md")
    assert GLANCE_HEADING not in md and len(FIGURE_RE.findall(md)) == 1
    html = docs.render_preview_html(s, proposal.id)
    assert GLANCE_HEADING not in html and html.count('<figure class="chart"') == 1
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / "docx")
    doc = Document(tmp_path / "docx" / record.storage_key)
    assert GLANCE_HEADING not in _docx_toc(doc) and "Overview & Objectives" in _docx_toc(doc)
    assert GLANCE_HEADING not in _docx_sections(doc) and len(_docx_figures(tmp_path / "docx" / record.storage_key)) == 1


def test_include_glance_false_skips_the_investment_render(fake_render, standard_bound) -> None:
    s, proposal, _ = standard_bound
    _set(s, proposal, include_glance=False)
    bound = engagement_binding.bind(s, proposal, docs.latest_proposal_draft(s, proposal.id), charts=True)
    assert set(bound.engine_charts["images"]) == {"phases"} and bound.engine_charts["omitted"] == []


def test_include_charts_false_keeps_page(fake_render, standard_bound) -> None:
    s, proposal, tmp_path = standard_bound
    _set(s, proposal, include_charts=False)
    md = _markdown(s, proposal, tmp_path / "md")
    assert f"# {GLANCE_HEADING}" in md and SUMMARY in _section(md, GLANCE_HEADING) and "Figure:" not in md
    html = docs.render_preview_html(s, proposal.id)
    assert GLANCE_HEADING in html and "<figure" not in html
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / "docx")
    assert GLANCE_HEADING in _docx_sections(Document(tmp_path / "docx" / record.storage_key))
    assert _docx_figures(tmp_path / "docx" / record.storage_key) == []


def test_no_terms_one_chart(fake_render, standard_bound) -> None:
    from app.services.proposal_writer_service import _render_pricing_model_markdown

    s, proposal, tmp_path = standard_bound
    pricing = _render_pricing_model_markdown(STANDARD.pricing_model, "We bill as we go.")
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"source": "import"}),
                   output_json=STANDARD.model_copy(update={"pricing": pricing}).model_dump_json()))
    _set(s, proposal, payment_terms_json=None)
    md = _markdown(s, proposal, tmp_path / "md")
    glance = _section(md, GLANCE_HEADING)
    assert SUMMARY in glance and "| When |" not in glance and "Payment terms:" not in glance
    assert FIGURE_RE.findall(glance) == [] and len(FIGURE_RE.findall(md)) == 1


def test_stray_dollars_quiet_and_total_mismatch_scans(fake_render, standard_bound, monkeypatch) -> None:
    s, proposal, tmp_path = standard_bound
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "md")
    findings = json.loads(record.check_report_json)["findings"]
    assert not [f for f in findings if f["section"] == GLANCE_HEADING]
    md = open(tmp_path / "md" / record.storage_key, encoding="utf-8").read()
    facts = docs.standard_facts(proposal, s.get(Client, proposal.client_id), None, docs.latest_proposal_draft(s, proposal.id), "md",
                                docs.get_profile(s))
    text = extract.from_markdown(md)
    assert "$" in _section(md, GLANCE_HEADING) and not check_stray_dollars(text, facts)
    assert not check_total_mismatch(text, facts)

    real = docs.glance_markdown
    monkeypatch.setattr(docs, "glance_markdown", lambda *a, **k: real(*a, **k) + "\n\nTotal project price: $99,999.")
    edited = _markdown(s, proposal, tmp_path / "edited")
    hits = check_total_mismatch(extract.from_markdown(edited), facts)
    assert [h.section for h in hits] == [GLANCE_HEADING] and "$99,999" in hits[0].message

    # The page's own whole-engagement figures are checked too: the final Cumulative and the summary's total.
    def tampered(*a, **k):
        body = real(*a, **k)
        head, _, tail = body.rpartition("$36,000 |")
        return (head + "$35,000 |" + tail).replace("for $36,000.", "for $40,000.")

    monkeypatch.setattr(docs, "glance_markdown", tampered)
    edited = _markdown(s, proposal, tmp_path / "cumulative")
    hits = check_total_mismatch(extract.from_markdown(edited), facts)
    assert sorted(h.message.split(" $")[0] for h in hits) == ["Glance final cumulative", "Glance summary total"]
    assert all(h.section == GLANCE_HEADING for h in hits) and "$35,000" in " ".join(h.message for h in hits)
    monkeypatch.setattr(docs, "glance_markdown", real)
    word = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / "docx")
    html = docs.render_preview_html(s, proposal.id)
    for exported in (extract.from_docx(tmp_path / "docx" / word.storage_key), extract.from_print_html(html)):
        assert not check_total_mismatch(exported, facts)
        glance = next(sec.text for sec in exported.sections if sec.heading == GLANCE_HEADING)
        assert {label for label, *_ in _glance_totals(glance)} == {"summary total", "final cumulative"}


def test_glance_heading_match_is_exact() -> None:
    from app.services.export_check.model import ExportFacts

    authored = extract.from_markdown("# Overview & Objectives\n\n## At a glance\n\nIt costs $5,000.\n")
    assert [h.section for h in check_stray_dollars(authored, ExportFacts(format="md"))] == ["At a glance"]
    page = extract.from_markdown(f"# {GLANCE_HEADING}\n\nIt costs $5,000.\n")
    assert check_stray_dollars(page, ExportFacts(format="md")) == []


def test_packet_includes_glance_without_markers(fake_render, standard_bound) -> None:
    from app.services.adversarial.packet import build_packet

    s, proposal, _ = standard_bound
    packet = build_packet(s, proposal, STANDARD.model_dump(), "rev")
    rendered = next(d["text"] for d in packet["documents"] if d["document_id"] == "proposal")
    assert f"# {GLANCE_HEADING}" in rendered and SUMMARY in rendered and "| When | Invoice | Amount | Cumulative |" in rendered
    assert "<!-- chart:" not in str(packet) and "<svg" not in str(packet) and "Figure:" not in rendered


def test_packet_hash_ignores_include_glance(fake_render, standard_bound) -> None:
    from app.services.adversarial.packet import build_packet

    s, proposal, _ = standard_bound
    on = build_packet(s, proposal, STANDARD.model_dump(), "rev")
    _set(s, proposal, include_glance=False)
    off = build_packet(s, proposal, STANDARD.model_dump(), "rev")
    assert on["content_sha256"] == off["content_sha256"] and on["packet_sha256"] == off["packet_sha256"]
    rendered = next(d["text"] for d in off["documents"] if d["document_id"] == "proposal")
    assert f"# {GLANCE_HEADING}" in rendered and f"- [{GLANCE_HEADING}]" in rendered  # reviewers see the full page
    assert GLANCE_HEADING not in _markdown(s, proposal, standard_bound[2] / "md")  # the switch still governs exports


def test_gov_planning_thunderstaff_identical(fake_render, standard_bound, session, monkeypatch) -> None:  # noqa: F811
    import app.services.proposal_writer_service as writer

    def both(s, proposal, out):
        with_ws12 = _markdown(s, proposal, out)
        with monkeypatch.context() as m:
            m.setattr(engagement_binding, "bind", lambda _s, _p, draft, **_k: draft)
            without = _markdown(s, proposal, out)
        return with_ws12, without

    gov = seed(session, context=False)
    generate(session, gov)
    tmp = standard_bound[2]
    a, b = both(session, gov, tmp / "gov")
    assert a == b and GLANCE_HEADING not in a

    s, proposal, _ = standard_bound
    with monkeypatch.context() as m:
        m.setattr(writer, "_proposal_campaigns", lambda p: [Campaign(name="T", variant="thunderstaff_subscription")])
        a, b = both(s, proposal, tmp / "thunder")
    assert a == b and GLANCE_HEADING not in a

    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"engagement_kind": "greenfield"}),
                   output_json=STANDARD.model_dump_json()))
    s.commit()
    a, b = both(s, proposal, tmp / "planning")
    assert a == b and GLANCE_HEADING not in a


def test_include_glance_patch_and_null_rejected(visual_api) -> None:
    url = f"/api/v1/proposals/{visual_api.proposal.id}"
    assert visual_api.http.get(url).json()["include_glance"] is True
    response = visual_api.http.patch(url, json={"include_glance": False})
    assert response.status_code == 200 and response.json()["include_glance"] is False
    response = visual_api.http.patch(url, json={"include_glance": None})
    assert response.status_code == 422 and response.json()["detail"] == "include_glance cannot be null"
    assert visual_api.http.get(url).json()["include_glance"] is False


def test_include_glance_stays_out_of_review_binding_and_writer_context(visual_db, monkeypatch) -> None:
    from app.schemas.proposal_writer import ProposalWriterRequest
    from app.services import proposal_writer_service as pws
    from app.services.adversarial.packet import proposal_binding

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {})
    p = visual_db.proposal
    visual_db.session.refresh(p)
    assert "include_glance" in p.model_dump(mode="json") and "include_glance" not in proposal_binding(p)
    context = pws._proposal_context(p, visual_db.session.get(Client, p.client_id), [], None, ProposalWriterRequest(), session=visual_db.session)
    assert "include_glance" not in context


def test_engine_basis_glance_uses_the_engine_pricing_terms(fake_render, offered) -> None:
    from app.services.engine_pricing import payment_terms_text

    s, proposal, run, tmp_path = offered
    md = _markdown(s, proposal, tmp_path / "md")
    glance, pricing = _section(md, GLANCE_HEADING), _section(md, "Pricing")
    terms = payment_terms_text(s, proposal)
    assert terms in pricing and "Payment terms:" not in glance and "Ongoing support" not in glance
    assert len(FIGURE_RE.findall(glance)) == 1 and len(FIGURE_RE.findall(pricing)) == 3


RATIONALE = ("These are provisional internal T&M planning allowances; budget fit is not yet demonstrated against the "
             "client's $60,000 signal. Resolve whether the proposal represents the full scope.")


@pytest.fixture
def rationale_bound(standard_bound):
    """standard_bound with the pricing expert's internal reasoning on the stored model (WS12 final fix 1)."""
    s, proposal, tmp_path = standard_bound
    model = STANDARD.pricing_model.model_copy(update={"constraint_rationale": RATIONALE, "deferred_items": ["Reporting rollout."]})
    draft = STANDARD.model_copy(update={"pricing_model": model})
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"source": "import"}),
                   output_json=draft.model_dump_json()))
    s.commit()
    return s, proposal, tmp_path, draft


def _docx_text(path) -> str:
    doc = Document(path)
    cells = [cell.text for table in doc.tables for row in table.rows for cell in row.cells]
    return "\n".join([p.text for p in doc.paragraphs] + cells)


def _no_rationale(text: str) -> None:
    assert "internal" not in text and "$60,000" not in text


def test_constraint_rationale_never_reaches_the_client(fake_render, rationale_bound) -> None:
    s, proposal, tmp_path, _ = rationale_bound
    md = _markdown(s, proposal, tmp_path / "md")
    glance = _section(md, GLANCE_HEADING)
    assert "- Blended billing rate of $150/hr, at a recommended 20 hrs/week." in glance
    assert docs.latest_proposal_draft(s, proposal.id).pricing_model.constraint_rationale == RATIONALE
    _no_rationale(md)
    html = docs.render_preview_html(s, proposal.id)
    assert "Blended billing rate of $150/hr" in html
    _no_rationale(html)
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / "docx")
    text = _docx_text(tmp_path / "docx" / record.storage_key)
    assert "Blended billing rate of $150/hr" in text
    _no_rationale(text)


@needs_chromium
def test_constraint_rationale_never_reaches_the_packet(fake_render, rationale_bound) -> None:
    from app.services.adversarial.packet import build_packet

    s, proposal, _, draft = rationale_bound
    packet = build_packet(s, proposal, draft.model_dump(), "rev")
    rendered = next(d["text"] for d in packet["documents"] if d["document_id"] == "proposal")
    assert f"# {GLANCE_HEADING}" in rendered and "Blended billing rate of $150/hr" in rendered
    _no_rationale(rendered)


def test_first_content_page_pointer_allows_any_space() -> None:
    from app.services.export_check.checks import _first_content_page

    pages = ["cover", "toc", "history", "See Scope Limitations (Phase 1).", "See\nScope Limitations (Phase 1).",
             "Scope Limitations (Phase 1) start here."]
    assert _first_content_page(pages, "Scope Limitations (Phase 1)") == 5


def test_fixed_price_glance_has_no_month_rows() -> None:
    from app.schemas.payment_terms import PaymentTerms
    from app.services.engagement import from_pricing_model, glance_markdown
    schedule = from_pricing_model(STANDARD.pricing_model, PaymentTerms(type="net", advance_percent=20, net_days=30))
    body = glance_markdown(schedule, STANDARD, terms_text="Payment terms: x", scope_hidden=False, chart=False)
    assert "| When | Invoice | Amount | Cumulative |" in body and "Month " not in body and "acceptance" in body
