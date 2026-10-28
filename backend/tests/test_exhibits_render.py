# backend/tests/test_exhibits_render.py
from pathlib import Path

import pytest
from docx import Document as DocxDocument
from sqlmodel import Session, SQLModel, create_engine

import app.services.document_service as docs
from app.models import Client, Proposal
from app.schemas.proposal_writer import Exhibit, ProposalDraft
from app.services import exhibits as ex

TABLE = Exhibit(title="Capacity options", intro="Two staffing options.", columns=["Team", "Finish"], rows=[["6 people", "Mar 31, 2027"]], source="writer")


def draft(items) -> ProposalDraft:
    return ProposalDraft(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=["x"], pricing="Total $1,000.", executive_summary="Pat, thanks.", adversarial_estimate_notes=[], exhibits=items)


@pytest.fixture
def env(monkeypatch, tmp_path):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(docs, "get_settings", lambda: type("S", (), {"generated_documents_dir": str(tmp_path)})())
    with Session(engine) as s:
        client = Client(company_name="Golden Co", contact_name="Pat Golden", contact_email="pat@golden.example")
        s.add(client)
        s.commit()
        proposal = Proposal(client_id=client.id, title="Pilot", msa_template="none")
        s.add(proposal)
        s.commit()
        s.refresh(proposal)
        yield s, proposal, client, tmp_path


def markdown(env, items) -> str:
    s, proposal, client, tmp_path = env
    return docs._render_markdown(proposal, client, [], None, draft(items), tmp_path)


def test_heading_and_table_helpers() -> None:
    assert ex.exhibit_heading(0, TABLE) == "Appendix A — Capacity options"
    assert ex.exhibit_heading(7, TABLE).startswith("Appendix H — ")
    assert ex.exhibit_table_markdown(TABLE).splitlines() == ["| Team | Finish |", "| --- | --- |", "| 6 people | Mar 31, 2027 |"]


def test_markdown_has_the_section_between_pricing_and_summary_and_a_toc_entry(env) -> None:
    text = markdown(env, [TABLE])
    assert text.index("# Pricing") < text.index("# Appendices") < text.index("# Executive Summary")
    assert "## Appendix A — Capacity options" in text and "Two staffing options." in text
    assert "| 6 people | Mar 31, 2027 |" in text
    assert "- [Appendices](#appendices)" in text


def test_no_section_and_no_toc_entry_without_exhibits(env) -> None:
    text = markdown(env, [])
    assert "# Appendices" not in text and "[Appendices]" not in text


def test_print_html_gives_the_section_its_class(env) -> None:
    html_text = docs._markdown_text_to_print_html(markdown(env, [TABLE]), env[3], "Pilot")
    assert '<section class="section appendices' in html_text and "<h2>Appendix A — Capacity options</h2>" in html_text


def test_docx_renders_heading_intro_and_table(env, monkeypatch) -> None:
    s, proposal, client, tmp_path = env
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda _s, _pid: draft([TABLE]))
    record = docs.generate_docx(s, proposal.id)
    document = DocxDocument(tmp_path / record.storage_key)
    paragraphs = [p.text for p in document.paragraphs]
    assert any(text.endswith("\tAppendices") for text in paragraphs) and "Appendix A — Capacity options" in paragraphs and "Two staffing options." in paragraphs
    assert any(t.rows[0].cells[0].text == "Team" and t.rows[1].cells[1].text == "Mar 31, 2027" for t in document.tables)


def test_upwork_safe_sanitizes_exhibit_cells_in_docx_and_markdown(env, monkeypatch) -> None:
    s, proposal, client, tmp_path = env
    proposal.upwork_safe = True
    s.add(proposal)
    s.commit()
    leaky = TABLE.model_copy(update={"rows": [["Contact", "pat@golden.example"]]})
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda _s, _pid: draft([leaky]))
    document = DocxDocument(tmp_path / docs.generate_docx(s, proposal.id).storage_key)
    cells = [c.text for t in document.tables for r in t.rows for c in r.cells]
    assert "pat@golden.example" not in cells and "##########" not in cells
    assert [r.cells[1].text for t in document.tables for r in t.rows if r.cells[0].text == "Contact"] == [""]
    assert "pat@golden.example" not in markdown(env, [leaky])


def test_upwork_safe_sanitizes_exhibit_titles_in_docx(env, monkeypatch) -> None:
    s, proposal, client, tmp_path = env
    proposal.upwork_safe = True
    s.add(proposal)
    s.commit()
    leaky = TABLE.model_copy(update={"title": "Contacts at pat@golden.example"})
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda _s, _pid: draft([leaky]))
    paragraphs = [p.text for p in DocxDocument(tmp_path / docs.generate_docx(s, proposal.id).storage_key).paragraphs]
    assert not any("pat@golden.example" in p for p in paragraphs)
