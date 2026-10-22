# backend/tests/test_export_check_extract.py
from app.models import Client, Proposal
from app.schemas.company_profile import CompanyProfile
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft
from app.services.export_check.extract import from_docx, from_markdown, from_print_html
from app.services.export_check.facts import pricing_total, resolve_terms, standard_facts

MD = """# Proposal for Acme

# Overview & Objectives

Body with $5.

# Pricing

## Milestones

| M1 | $1,600 |

# **Master Services Agreement**

# **3  Fees Expenses and Payment**

Pay within thirty (30) days.

# **Exhibit A Statement of Work**

## **Fees and Payment**

Upwork escrow.
"""


def by_heading(text):
    return {s.heading: s for s in text.sections}


def test_markdown_sections_tops_and_contract_flags() -> None:
    sections = by_heading(from_markdown(MD))
    assert sections["Overview & Objectives"].authored and not sections["Overview & Objectives"].in_contract
    assert sections["Milestones"].top == "Pricing"
    assert sections["3 Fees Expenses and Payment"].in_contract and not sections["3 Fees Expenses and Payment"].authored
    assert sections["Fees and Payment"].in_sow and sections["Fees and Payment"].authored


def test_msa_boilerplate_is_not_authored() -> None:
    sections = by_heading(from_markdown(MD))
    assert "thirty (30) days" in sections["3 Fees Expenses and Payment"].text  # headings are whitespace-collapsed
    assert not sections["3 Fees Expenses and Payment"].authored


def test_print_html_drops_style_and_keeps_visible_text() -> None:
    html = ("<html><head><style>h1{color:red}</style><title>T</title></head><body>"
            "<h1>Overview &amp; Objectives</h1><p>We **will** help.</p>"
            "<h1>Pricing</h1><table><tr><td>M1</td><td>$1,600</td></tr></table>"
            "<h1>Master Services Agreement</h1><p>Boilerplate</p></body></html>")
    text = from_print_html(html, pdf_pages=["p1"])
    sections = by_heading(text)
    assert sections["Overview & Objectives"].text == "We **will** help."
    assert sections["Pricing"].text == "M1 | $1,600"
    assert sections["Master Services Agreement"].in_contract
    assert text.pdf_pages == ["p1"] and "color:red" not in " ".join(s.text for s in text.sections)


def test_docx_sections_tables_and_footer(tmp_path) -> None:
    from docx import Document

    document = Document()
    document.add_heading("Overview & Objectives", level=1)
    document.add_paragraph("Hello")
    document.add_heading("Pricing", level=1)
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "Total", "$1,600"
    document.add_heading("Master Services Agreement", level=1)
    document.add_paragraph("Boilerplate")
    document.sections[0].footer.paragraphs[0].text = "brandon@hoyack.com"
    path = tmp_path / "x.docx"
    document.save(path)
    sections = by_heading(from_docx(path))
    assert sections["Overview & Objectives"].text == "Hello"
    assert sections["Pricing"].text == "Total | $1,600"
    assert sections["Master Services Agreement"].in_contract
    assert "brandon@hoyack.com" in sections["Footer"].text


def test_pricing_total_prefers_the_draft_cost_model() -> None:
    draft = ProposalDraft(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=[],
                          pricing="p", executive_summary="e", adversarial_estimate_notes=[],
                          pricing_model=PricingCostModel(milestones=[dict(milestone="M1", scope="s", hours=10, estimate=1600)]))
    assert pricing_total(None, draft) == 1600
    assert pricing_total(None, draft.model_copy(update={"pricing_model": None})) is None


def test_resolve_terms_order_and_upwork_override() -> None:
    profile = CompanyProfile(default_payment_terms=PaymentTerms(type="net", net_days=30))
    proposal = Proposal(client_id=Client().id, title="t")
    assert resolve_terms(proposal, profile).type == "net"
    proposal.payment_terms_json = PaymentTerms(type="deposit_monthly").model_dump_json()
    assert resolve_terms(proposal, profile).type == "deposit_monthly"
    proposal.upwork_safe = True
    assert resolve_terms(proposal, profile).type == "upwork_escrow"


def test_standard_facts_report_msa_missing_without_a_template(monkeypatch) -> None:
    proposal = Proposal(client_id=Client().id, title="t", msa_template="none")
    facts = standard_facts(proposal, None, None, None, "pdf", CompanyProfile())
    assert facts.msa_missing == [] and facts.format == "pdf" and facts.is_gov is False


def _ensure_style(doc, name):
    from docx.enum.style import WD_STYLE_TYPE

    style = doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    style.base_style = doc.styles["Heading 1"]
    return style


def test_html_numbered_headings_are_stripped_outside_the_msa() -> None:
    text = from_print_html('<h1><span class="num">3</span>Pricing</h1><p>$1</p><h1>Master Services Agreement</h1><p>y</p><h1>1 Definitions</h1><p>x</p>')
    assert [s.heading for s in text.sections] == ["Pricing", "Master Services Agreement", "1 Definitions"]


def test_html_digit_only_heading_survives() -> None:
    text = from_print_html("<h1>2026</h1><p>body</p>")
    assert [s.heading for s in text.sections] == ["2026"]


def test_docx_section_heading_style_is_level_one(tmp_path) -> None:
    from docx import Document

    doc = Document()
    paragraph = doc.add_paragraph("2\tIssues You Face")
    paragraph.style = _ensure_style(doc, "Section Heading")
    doc.add_paragraph("body")
    doc.add_paragraph("1 Definitions", style="Heading 1")
    doc.add_paragraph("art")
    doc.save(tmp_path / "x.docx")
    sections = from_docx(tmp_path / "x.docx").sections
    assert sections[0].top == "Issues You Face"
    assert [s.heading for s in sections] == ["Issues You Face", "1 Definitions"]


def test_html_nested_span_inside_the_number_is_still_the_number() -> None:
    text = from_print_html('<h1><span class="num"><span>3</span>4</span>Pricing</h1><p>x</p>')
    assert [s.heading for s in text.sections] == ["Pricing"]


def test_html_unclosed_number_span_does_not_swallow_the_rest() -> None:
    text = from_print_html('<h1><span class="num">3</h1><p>after the heading</p>')
    assert [s.text for s in text.sections] == ["after the heading"]


def test_html_number_span_outside_a_heading_keeps_its_text() -> None:
    text = from_print_html('<h1>A</h1><p><span class="num">3</span> widgets</p>')
    assert text.sections[0].text == "3 widgets"


def test_docx_section_heading_with_only_a_number_is_body_text(tmp_path) -> None:
    from docx import Document

    doc = Document()
    doc.add_paragraph("2\t").style = _ensure_style(doc, "Section Heading")
    doc.add_paragraph("body")
    doc.save(tmp_path / "x.docx")
    sections = from_docx(tmp_path / "x.docx").sections
    assert [s.heading for s in sections] == ["Front matter"]
