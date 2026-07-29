from pathlib import Path

import pytest

from app.services.import_scan_service import scan_proposal_text

SAMPLE = Path(__file__).parent / "fixtures" / "normalized_proposal.md"


@pytest.fixture(scope="module")
def report():
    return scan_proposal_text(SAMPLE.read_text())


def test_maps_the_four_narrative_sections(report) -> None:
    assert set(report.sections) == {
        "overview_objectives",
        "issues_you_face",
        "solutions_that_define_success",
        "executive_summary",
    }
    for body in report.sections.values():
        assert body.strip()


def test_extracts_scope_limitations_as_a_list(report) -> None:
    assert len(report.scope_limitations) >= 2
    assert any("CoStar" in item for item in report.scope_limitations)


def test_captures_document_title(report) -> None:
    assert report.title == "Territory Harness"


def test_table_of_contents_is_ignored_not_unmapped(report) -> None:
    assert "Table of Contents" in report.ignored
    assert report.unmapped == []


def test_scope_of_work_becomes_qa_records(report) -> None:
    assert report.qa_records
    assert any("Scope of Work" in r["question"] for r in report.qa_records)
    assert any(r["answer"].strip() for r in report.qa_records)


def test_pricing_is_reference_only(report) -> None:
    assert "pricing_observed" in report.reference_only
    assert "$2,325" in report.reference_only["pricing_observed"]
    assert "pricing" not in report.sections


def test_pricing_section_body_never_becomes_a_narrative_section(report) -> None:
    """Figures that live under the Pricing heading stay reference-only."""
    joined = " ".join(report.sections.values()) + " ".join(report.scope_limitations)
    for figure in ("$56,550", "$29,550", "$15,000", "$2,250"):
        assert figure not in joined, figure


def test_figures_restated_in_narrative_prose_are_flagged_for_review(report) -> None:
    """The sample's Executive Summary quotes its own monthly and setup fees.

    Heading-level separation cannot catch that, so the scan surfaces every
    money/percentage token found in narrative text for the operator to resolve
    before the draft is used.
    """
    flagged = {f["figure"] for f in report.flagged_figures}
    assert "$2,325" in flagged
    assert "$750" in flagged
    assert any(f["location"] == "executive_summary" for f in report.flagged_figures)


def test_currency_and_percent_are_distinguished(report) -> None:
    """Percentages are often thresholds, not pricing; currency is the signal."""
    kinds = {f["figure"]: f["kind"] for f in report.flagged_figures}
    assert kinds["$2,325"] == "currency"
    assert kinds["95%"] == "percent"


def test_clean_narrative_flags_nothing() -> None:
    report = scan_proposal_text("# Overview\n\nNo figures here at all.\n")
    assert report.flagged_figures == []


def test_msa_is_detected_not_imported_verbatim(report) -> None:
    assert "msa_detected" in report.reference_only
    assert "Master Services Agreement" in report.reference_only["msa_detected"]
    for body in report.sections.values():
        assert "Limitation of Liability" not in body


def test_unknown_heading_is_reported_as_unmapped() -> None:
    report = scan_proposal_text("# 1. Overview & Objectives\n\nBody.\n\n# 9. Wombat Policy\n\nBody.\n")
    assert report.unmapped == ["9. Wombat Policy"]
    assert "overview_objectives" in report.sections


def test_synonym_headings_match() -> None:
    report = scan_proposal_text(
        "# Overview\n\nA.\n\n# Challenges\n\nB.\n\n# Investment\n\nC.\n\n# Summary\n\nD.\n"
    )
    assert report.sections["overview_objectives"] == "A."
    assert report.sections["issues_you_face"] == "B."
    assert report.sections["executive_summary"] == "D."
    assert report.reference_only["pricing_observed"] == "C."


def test_empty_document_scans_without_error() -> None:
    report = scan_proposal_text("")
    assert report.sections == {}
    assert report.unmapped == []
