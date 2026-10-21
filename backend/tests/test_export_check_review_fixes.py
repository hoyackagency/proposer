"""Regressions from the WS2 final review: false blocks on real client text, and lost earlier exports."""
import json
from types import SimpleNamespace

import pytest

import app.services.document_service as docs_module
from app.models import Client
from app.schemas.payment_terms import PaymentTerms
from app.services.export_check.extract import from_markdown
from app.services.export_check.model import ExportBlocked, ExportFacts, ExportText, Section
from app.services.export_check.runner import run

from tests.test_msa_2026 import TEMPLATE, add_unfillable_field, api, bound  # noqa: F401


def blocks(text: ExportText, facts: ExportFacts) -> list[str]:
    return [f.id for f in run(text, facts).blocking]


def doc(heading: str, body: str) -> ExportText:
    return ExportText(sections=[Section(heading=heading, top=heading, text=body)])


def test_thunderstaff_pricing_section_does_not_block() -> None:
    from app.services.pricing.thunderstaff import compute_pricing
    from app.services.variants.thunderstaff import render_pricing_section

    pricing = compute_pricing(connector_count=15, complexity="medium", term_months=24, build_cost=1875, setup_fee=750)
    markdown = "# Pricing\n\n" + render_pricing_section(pricing, None)
    assert blocks(from_markdown(markdown), ExportFacts(format="md")) == []


@pytest.mark.parametrize("sentence", [
    "Your gross margins have dropped since 2024.",
    "Project margins have narrowed on every install.",
    "Billable utilization across your consultants is unknown.",
    "Team utilization is tracked in spreadsheets.",
    "Plant capacity utilization is at 70%.",
    "You pay $2,000 a month in service fees to your legacy vendor.",
])
def test_client_business_vocabulary_never_blocks(sentence) -> None:
    assert blocks(doc("Issues You Face", sentence), ExportFacts(format="pdf")) == []


@pytest.mark.parametrize("sentence", [
    "Our margin on this engagement is healthy.",
    "Hoyack's target margin is 40%.",
    "Pricing assumes our bench utilization of 80%.",
    "A blended cost rate of $90 applies.",
])
def test_first_person_internal_mechanics_still_block(sentence) -> None:
    assert blocks(doc("Pricing", sentence), ExportFacts(format="pdf")) == ["internal_leak"]


@pytest.mark.parametrize("heading, sentence", [
    ("Issues You Face", "In total you lost about $45,000 on rework last quarter."),
    ("Appendix B — ROI", "Total savings | $360,000"),
    ("Pricing", "Total for Phase 2: $30,000"),
])
def test_narrative_and_roi_totals_do_not_block(heading, sentence) -> None:
    assert blocks(doc(heading, sentence), ExportFacts(format="pdf", pricing_total=19200)) == []


@pytest.mark.parametrize("heading, sentence", [
    ("Pricing", "Total project price: $21,000"),
    ("Pricing", "Total | | $21,000"),
    ("Fees and Payment", "Total fees: $21,000"),
])
def test_priced_totals_still_block_on_mismatch(heading, sentence) -> None:
    assert blocks(doc(heading, sentence), ExportFacts(format="pdf", pricing_total=19200)) == ["total_mismatch"]


@pytest.mark.parametrize("heading, sentence", [
    ("Solutions That Define Success", "Client feedback on each design is due within 5 days."),
    ("Pricing", "Client feedback on each design is due within 5 days."),
    ("Pricing", "Automation yields a net 15 hours saved per week."),
    ("Pricing", "Expect a 15% advance in scheduling accuracy."),
])
def test_non_payment_sentences_do_not_conflict(heading, sentence) -> None:
    facts = ExportFacts(format="pdf", payment_terms=PaymentTerms(type="net", advance_percent=20, net_days=30))
    assert blocks(doc(heading, sentence), facts) == []


@pytest.fixture
def out(bound, tmp_path, monkeypatch):
    http, s, proposal, draft, _ = bound
    directory = tmp_path / "out"
    monkeypatch.setattr(docs_module, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
    client = s.get(Client, proposal.client_id)
    client.entity_type, client.formation_jurisdiction, client.contact_title = "corporation", "Ohio", "President"
    s.add(client)
    s.commit()
    return s, proposal, client


@pytest.mark.parametrize("generate", [docs_module.generate_markdown, docs_module.generate_docx])
def test_blocked_export_keeps_the_earlier_export_of_the_same_version(out, generate, tmp_path) -> None:
    s, proposal, client = out
    directory = tmp_path / "out"
    earlier = generate(s, proposal.id)
    before = (directory / earlier.storage_key).read_bytes()
    add_unfillable_field(tmp_path / "MSA-2026.md")
    with pytest.raises(ExportBlocked):
        generate(s, proposal.id)
    assert (directory / earlier.storage_key).read_bytes() == before
    assert sorted(p.name for p in directory.iterdir()) == [earlier.storage_key]  # the blocked export left nothing
