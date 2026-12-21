"""Phase 13 (FB-22, OD-3): POST /imports/contract turns an uploaded contract file into Markdown. It stores nothing."""

from io import BytesIO

import pytest
from docx import Document
from fastapi.testclient import TestClient

from app.main import app

URL = "/api/v1/imports/contract"


@pytest.fixture
def client():
    return TestClient(app)


def post(client, name: str, data: bytes):
    return client.post(URL, files={"file": (name, data, "application/octet-stream")})


def consulting_docx(*, with_title: bool = True) -> bytes:
    doc = Document()
    if with_title:
        doc.add_paragraph("Consulting Agreement", style="Title")
    doc.add_paragraph("1. Services", style="Heading 1")
    body = doc.add_paragraph("The Consultant shall perform the ")
    body.add_run("Services").bold = True
    body.add_run(" under the laws of {{governing_law_state}}.")
    doc.add_paragraph("")  # empty paragraphs are dropped
    doc.add_paragraph("1.1 Scope", style="Heading 2")
    doc.add_paragraph("Strategy workshops", style="List Bullet")
    doc.add_paragraph("Implementation support", style="List Bullet")
    doc.add_paragraph("Deliver the final report", style="List Number")
    table = doc.add_table(rows=2, cols=3)
    for col, text in enumerate(["Milestone", "Date", "Fee | USD"]):
        table.rows[0].cells[col].text = text
    for col, text in enumerate(["Kickoff", "Week 1", "5,000"]):
        table.rows[1].cells[col].text = text
    out = BytesIO()
    doc.save(out)
    return out.getvalue()


# -- Task 1: Word and Markdown ---------------------------------------------------------------------------------------


def test_docx_contract_keeps_headings_lists_bold_tables_and_placeholders(client) -> None:
    res = post(client, "Consulting Agreement.docx", consulting_docx())
    assert res.status_code == 200, res.text
    body = res.json()
    md = body["body_markdown"]
    assert body["title_suggestion"] == "Consulting Agreement"
    assert md.startswith("# Consulting Agreement")
    lines = md.splitlines()
    assert "## 1. Services" in lines  # Heading 1 under a Title is level 2
    assert "### 1.1 Scope" in lines
    assert "**Services**" in md
    assert "{{governing_law_state}}" in md
    assert "- Strategy workshops" in lines and "- Implementation support" in lines
    assert "1. Deliver the final report" in lines
    assert "| Milestone | Date | Fee \\| USD |" in lines
    assert any(set(line.replace("|", "").replace(" ", "")) == {"-"} for line in lines)  # header separator row
    assert "| Kickoff | Week 1 | 5,000 |" in lines
    assert body["source_filename"] == "Consulting Agreement.docx"
    assert body["characters"] == len(md)
    assert body["warnings"] == []


def test_docx_without_title_keeps_heading_one_at_level_one(client) -> None:
    body = post(client, "services.docx", consulting_docx(with_title=False)).json()
    lines = body["body_markdown"].splitlines()
    assert lines[0] == "# 1. Services"
    assert "## 1.1 Scope" in lines
    assert body["title_suggestion"] == "1. Services"


def test_markdown_and_text_uploads(client) -> None:
    md = "\n\n# Mutual NDA\x00\n\nThe parties agree to {{term_months}} months.\n\n"
    body = post(client, "nda.md", md.encode()).json()
    assert body["body_markdown"] == "# Mutual NDA\n\nThe parties agree to {{term_months}} months."
    assert body["title_suggestion"] == "Mutual NDA"
    assert body["warnings"] == []

    txt = "Terms and Conditions\n\nPayment is due in 30 days.\n"
    body = post(client, "standard-terms.txt", txt.encode()).json()
    assert body["body_markdown"] == txt.strip()
    assert body["title_suggestion"] == "standard-terms"
    assert body["characters"] == len(txt.strip())


def test_extract_text_output_is_unchanged_for_the_same_docx(client) -> None:
    res = client.post("/api/v1/imports/extract-text", files={"file": ("c.docx", consulting_docx(), "application/octet-stream")})
    assert res.status_code == 200
    text = res.json()["text"]
    assert "#" not in text and "**" not in text
    assert text.startswith("Consulting Agreement\n\n1. Services\n\nThe Consultant shall perform the Services")
    assert "Milestone | Date | Fee | USD" in text
