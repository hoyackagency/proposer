"""The export check knows the quote block: its rows are not the hours total, and its summary must match the computed totals."""
from decimal import Decimal
from pathlib import Path

import pytest

import app.services.document_service as docs
from app.models import Client
from app.services import docx_theme, quote
from app.services.export_check import extract
from app.services.export_check.checks import REGISTRY, check_quote_total_mismatch, check_total_mismatch
from app.services.export_check.facts import pricing_total, standard_facts
from app.services.export_check.model import ExportFacts, ExportText, Section
from app.services.export_check.runner import run
from tests.quote_fixtures import draft_with, mixed_quote, pricing_model, quote_line

CONTRACT_ROW = "| Contract value over 12 months | $"


def _markdown(proposal, draft, tmp_path: Path) -> str:
    return docs._render_markdown(proposal, Client(company_name="C"), [], None, draft, tmp_path)


def _facts(proposal, draft) -> ExportFacts:
    return ExportFacts(format="md", pricing_total=pricing_total(None, draft),
                       quote_totals=quote.totals(proposal, draft) if quote.has_quote(proposal) else None)


def _ids(report) -> list[str]:
    return [finding.id for finding in report.findings]


def test_registry_has_the_block_check() -> None:
    assert list(REGISTRY).index("quote_total_mismatch") == list(REGISTRY).index("total_mismatch") + 1
    assert REGISTRY["quote_total_mismatch"].default == "block"


def test_quote_block_passes_all_checks(tmp_path) -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    text = extract.from_markdown(_markdown(proposal, draft, tmp_path))
    facts = _facts(proposal, draft)
    assert facts.quote_totals is not None and facts.pricing_total == 1950
    report = run(text, facts)
    assert not [f for f in report.findings if f.id in {"total_mismatch", "quote_total_mismatch", "stray_dollars"}]
    assert check_total_mismatch(text, facts) == [] and check_quote_total_mismatch(text, facts) == []


def test_hours_total_check_still_flags_a_real_wrong_total(tmp_path) -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    markdown = _markdown(proposal, draft, tmp_path).replace("# Pricing\n", "# Pricing\n\nTotal project price: $9,999.\n", 1)
    report = run(extract.from_markdown(markdown), _facts(proposal, draft))
    assert _ids(report) == ["total_mismatch"] and "$9,999" in report.findings[0].message


def test_tampered_contract_value_blocks(tmp_path) -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    markdown = _markdown(proposal, draft, tmp_path)
    good = quote.totals(proposal, draft).contract_value
    assert f"{CONTRACT_ROW}{good:,.2f} |" in markdown
    tampered = markdown.replace(f"{CONTRACT_ROW}{good:,.2f} |", f"{CONTRACT_ROW}1.00 |")
    report = run(extract.from_markdown(tampered), _facts(proposal, draft))
    assert _ids(report) == ["quote_total_mismatch"]
    finding = report.findings[0]
    assert finding.severity == "block" and finding.section == "Pricing"
    assert "Contract value over 12 months" in finding.message and "$1.00" in finding.message and f"${good:,.2f}" in finding.message


def test_penny_tolerance_and_wrong_term(tmp_path) -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    markdown = _markdown(proposal, draft, tmp_path)
    good = quote.totals(proposal, draft).contract_value
    off_by_dollar = markdown.replace(f"{CONTRACT_ROW}{good:,.2f} |", f"{CONTRACT_ROW}{good + 1:,.2f} |")
    assert _ids(run(extract.from_markdown(off_by_dollar), _facts(proposal, draft))) == ["quote_total_mismatch"]  # a dollar is not a cent
    within = markdown.replace(f"{CONTRACT_ROW}{good:,.2f} |", f"{CONTRACT_ROW}{good + Decimal('0.01'):,.2f} |")
    assert _ids(run(extract.from_markdown(within), _facts(proposal, draft))) == []
    wrong_term = markdown.replace("Contract value over 12 months", "Contract value over 24 months")
    report = run(extract.from_markdown(wrong_term), _facts(proposal, draft))
    assert _ids(report) == ["quote_total_mismatch"] and "24 months" in report.findings[0].message


def test_lines_without_block_blocks(tmp_path) -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    markdown = _markdown(proposal, draft, tmp_path)
    block = quote.quote_markdown(proposal, draft)
    assert block in markdown
    report = run(extract.from_markdown(markdown.replace(block, "")), _facts(proposal, draft))
    assert _ids(report) == ["quote_total_mismatch"]
    assert report.findings[0].severity == "block" and "not shown in Pricing" in report.findings[0].message


def test_no_lines_no_new_findings(tmp_path) -> None:
    proposal, draft = mixed_quote()
    proposal.quote_lines = []
    text = extract.from_markdown(_markdown(proposal, draft, tmp_path))
    facts = _facts(proposal, draft)
    assert facts.quote_totals is None
    assert check_quote_total_mismatch(text, facts) == []
    with_check = run(text, facts)
    without = dict(REGISTRY)
    without.pop("quote_total_mismatch")
    import app.services.export_check.runner as runner
    original = runner.REGISTRY
    runner.REGISTRY = without
    try:
        baseline = run(text, facts)
    finally:
        runner.REGISTRY = original
    assert [f.model_dump(exclude={"checked_at"}) for f in with_check.findings] == [f.model_dump(exclude={"checked_at"}) for f in baseline.findings]


def test_standard_facts_compute_totals_from_the_bound_draft() -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    from app.schemas.company_profile import CompanyProfile
    facts = standard_facts(proposal, None, None, draft, "md", CompanyProfile())
    assert facts.quote_totals == quote.totals(proposal, draft)
    proposal.quote_lines = []
    assert standard_facts(proposal, None, None, draft, "md", CompanyProfile()).quote_totals is None


def _doc(pricing: str | None, sow: str | None) -> ExportText:
    sections = []
    if pricing is not None:
        sections.append(Section("Pricing", "Pricing", pricing))
    if sow is not None:
        sections.append(Section("Exhibit A: Statement of Work", "Master Services Agreement", sow, in_contract=True, in_sow=True))
    return ExportText(sections=sections)


@pytest.fixture
def block_text():
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    return _facts(proposal, draft), quote.quote_markdown(proposal, draft)


def test_sow_is_required_and_checked_only_when_present(block_text) -> None:
    facts, block = block_text
    assert check_quote_total_mismatch(_doc(block, None), facts) == []
    assert check_quote_total_mismatch(_doc(block, block), facts) == []
    missing = check_quote_total_mismatch(_doc(block, "Fees: see Pricing."), facts)
    assert [h.section for h in missing] == ["Exhibit A: Statement of Work"] and "Statement of Work" in missing[0].message
    wrong = block.replace("| Annual recurring | $30,000.00 |", "| Annual recurring | $29,000.00 |")
    assert wrong != block
    hits = check_quote_total_mismatch(_doc(block, wrong), facts)
    assert [h.section for h in hits] == ["Exhibit A: Statement of Work"] and "Annual recurring" in hits[0].message
    both = check_quote_total_mismatch(_doc(wrong, wrong), facts)
    assert [h.section for h in both] == ["Pricing", "Exhibit A: Statement of Work"]


def test_rendered_table_forms_are_read(block_text) -> None:
    """Word and print HTML give the summary as `Label | Amount` lines, with no outer pipes and no separator row."""
    facts, block = block_text
    rendered = "\n".join(line.strip("|").strip().replace(" | ", " | ") for line in block.splitlines() if "---" not in line)
    assert check_quote_total_mismatch(_doc(rendered, None), facts) == []
    tampered = rendered.replace("Due at signing | $", "Due at signing | $1")
    hits = check_quote_total_mismatch(_doc(tampered, None), facts)
    assert len(hits) == 1 and "Due at signing" in hits[0].message


def test_missing_summary_names_pricing_when_it_is_not_the_first_section(block_text) -> None:
    facts, _block = block_text
    text = ExportText(sections=[Section("Executive Summary", "Executive Summary", "We will help."), Section("Pricing", "Pricing", "Fees are fixed.")])
    hits = check_quote_total_mismatch(text, facts)
    assert [h.section for h in hits] == ["Pricing"]


def _real_extractions(proposal, draft, tmp_path: Path) -> dict[str, ExportText]:
    """The Pricing text through the real Word writer and extractor, and the whole markdown through the real print HTML and extractor."""
    from docx import Document

    docx_path = tmp_path / "pricing.docx"
    doc = Document()
    docx_theme.apply_styles(doc, docs.HOYACK)
    doc.add_paragraph("Pricing", style="Heading 1")
    docs._add_multiline_text(doc, docs._pricing_text(proposal, draft))
    doc.save(docx_path)
    markdown = _markdown(proposal, draft, tmp_path)
    html = docs._markdown_text_to_print_html(markdown, tmp_path, "t", header=("A", "B"))
    return {"docx": extract.from_docx(docx_path), "pdf": extract.from_print_html(html)}


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
def test_real_word_and_print_text_pass_and_tampering_is_caught(fmt, tmp_path) -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    text = _real_extractions(proposal, draft, tmp_path)[fmt]
    pricing = next(s for s in text.sections if s.heading == "Pricing")
    lines = pricing.text.split("\n")
    before = lines[lines.index("Quote Summary | Amount") - 1]
    if fmt == "pdf":  # the Word writer leaves an empty paragraph between tables; the print HTML has no break at all
        assert "|" in before, "the summary must directly follow the previous table's last row in the extracted print text"
    facts = ExportFacts(format=fmt, pricing_total=1950, quote_totals=quote.totals(proposal, draft))
    report = run(text, facts)
    assert not [f for f in report.findings if f.id in {"total_mismatch", "quote_total_mismatch"}], report.findings
    good = f"{quote.totals(proposal, draft).contract_value:,.2f}"
    tampered = ExportText(sections=[Section(s.heading, s.top, s.text.replace(f"Contract value over 12 months | ${good}", "Contract value over 12 months | $1.00"), s.in_contract, s.in_sow) for s in text.sections])
    hits = [f for f in run(tampered, facts).findings if f.id == "quote_total_mismatch"]
    assert len(hits) == 1 and "Contract value over 12 months" in hits[0].message and hits[0].section == "Pricing"


def test_contiguous_tables_are_split_and_a_neighbour_table_is_not_masked() -> None:
    from app.services.export_check.checks import _quote_tables, _without_quote_tables

    contiguous = "\n".join(["Item | Qty | Unit price | Billing", "Log | 5 | $1.00 per GB | Monthly", "Quote Summary | Amount",
                            "Monthly recurring | $5.00", "Milestone | Hours | Estimate", "Build | 5 | $700.00"])
    tables = _quote_tables(contiguous)
    assert [t[0][0] for t in tables] == ["Item", "Quote Summary"] and [len(t[1]) for t in tables] == [1, 1]
    assert _without_quote_tables(contiguous).split("\n")[-2:] == ["Milestone | Hours | Estimate", "Build | 5 | $700.00"]


def test_hours_price_with_an_added_item_states_one_total(tmp_path) -> None:
    """17-36: the at-a-glance page called the hours alone "Total price", and Pricing listed both amounts without their sum."""
    from uuid import uuid4

    from app.models.proposal import Proposal
    from app.schemas.quote import QuoteTerms
    from app.services import engagement

    proposal = Proposal(client_id=uuid4(), title="Email move", include_glance=True)
    proposal.quote_terms_json = QuoteTerms(term_months=12, renewal="renew", deposit_basis="one_time_percent").model_dump_json()
    draft = draft_with(pricing_model())
    schedule = engagement.from_pricing_model(draft.pricing_model, draft.pricing_model.payment_terms)
    draft = draft.model_copy(update={"engagement": {"schedule": schedule, "terms_text": "Payment terms: 20% deposit, then monthly."}})
    client = Client(company_name="C")

    def glance(markdown: str) -> str:
        return markdown[markdown.index(f"# {engagement.GLANCE_HEADING}\n"):markdown.index("# Overview & Objectives\n")]

    alone = _markdown(proposal, draft, tmp_path)
    assert "for $1,950." in glance(alone) and "listed in Pricing" not in glance(alone) and "| Total price |" not in alone
    assert docs._print_tiles(proposal, client, draft)[0] == ("Total price", "$1,950")

    proposal.quote_lines = [quote_line(0, "Mailbox licence", "physical_good", "one_time", "1", "100.00", proposal_id=proposal.id)]
    totals = quote.totals(proposal, draft)
    assert (totals.one_time_total, totals.due_at_signing) == (Decimal("2050.00"), Decimal("410.00"))
    markdown = _markdown(proposal, draft, tmp_path)
    page = glance(markdown)
    assert "for $1,950. " in page and "| Kickoff | Deposit | $390 | $390 |" in page  # the milestones' own price and schedule stay
    assert ("With the items listed in Pricing, the total price is $2,050, and $410 is due at signing. "
            "The payments below are for the milestones only.") in page
    assert docs._print_tiles(proposal, client, draft)[0] == ("Total price", "$2,050")
    assert ("| Services (hours-based, above) | $1,950.00 |\n| Products and one-time fees | $100.00 |\n| Total price | $2,050.00 |\n"
            "| Due at signing | $410.00 |") in markdown
    report = run(extract.from_markdown(markdown), _facts(proposal, draft))
    assert not [f for f in report.findings if f.id in {"total_mismatch", "quote_total_mismatch", "stray_dollars"}]
    wrong = markdown.replace("| Total price | $2,050.00 |", "| Total price | $2,000.00 |")
    assert "quote_total_mismatch" in _ids(run(extract.from_markdown(wrong), _facts(proposal, draft)))

    # A monthly price beside it: said once and a month, and all of it only with its months.
    proposal.quote_lines.append(quote_line(1, "Help desk", "recurring_service", "monthly", "1", "100.00", proposal_id=proposal.id))
    markdown = _markdown(proposal, draft, tmp_path)
    assert "With the items listed in Pricing, the price is $2,050 once and $100 a month for 12 months, $3,250 in all, and $410 is due" in glance(markdown)
    assert docs._print_tiles(proposal, client, draft)[0] == ("Price, for 12 months", "$2,050 once and $100 a month")
    report = run(extract.from_markdown(markdown), _facts(proposal, draft))
    assert not [f for f in report.findings if f.id in {"total_mismatch", "quote_total_mismatch", "stray_dollars"}]
