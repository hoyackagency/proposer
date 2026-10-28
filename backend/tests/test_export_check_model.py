# backend/tests/test_export_check_model.py
import json

from app.models import Client, Proposal
from app.services.export_check.model import CheckReport, ExportBlocked, Finding, Section, excerpt
from app.services.export_check.patterns import CONTACT_PATTERNS, UPWORK_PLACEHOLDER
from app.services.layout.report import LayoutReport, LeftPage, PageOut, PlacedWording, RepairOut
import app.services.document_service as docs


def test_section_authored_outside_contract_or_inside_sow() -> None:
    assert Section(heading="Pricing", top="Pricing", text="x").authored
    assert not Section(heading="6 No Warranties", top="6 No Warranties", text="x", in_contract=True).authored
    assert Section(heading="Fees and Payment", top="Exhibit A Statement of Work", text="x", in_contract=True, in_sow=True).authored


def test_report_blocking_and_round_trip() -> None:
    report = CheckReport(format="pdf", findings=[
        Finding(id="placeholder", severity="block", section="Pricing", message="m"),
        Finding(id="stray_dollars", severity="warn", section="Overview", message="m"),
    ])
    assert [f.id for f in report.blocking] == ["placeholder"]
    again = CheckReport.model_validate_json(report.model_dump_json())
    assert again.findings == report.findings and again.forced is False and again.overridden == []
    error = ExportBlocked(report)
    assert error.report is report and str(error) == "export blocked"


def test_excerpt_is_short_and_single_line() -> None:
    text = "a" * 200 + " {{client_entity_type}}\n" + "b" * 200
    start = text.index("{{")
    snippet = excerpt(text, start, start + len("{{client_entity_type}}"))
    assert "{{client_entity_type}}" in snippet and len(snippet) <= 82 and "\n" not in snippet


def test_scrubber_still_scrubs_everything_the_patterns_find() -> None:
    proposal = Proposal(client_id=Client().id, title="t", upwork_safe=True)
    raw = "Mail brandon@hoyack.com, call (210) 555-0100, see www.hoyack.com or https://calendly.com/hoyack/30min. 118 Broadway, Suite 221, San Antonio, Texas 78205"
    scrubbed = docs._upwork_safe_text(raw, proposal, None)
    for _label, pattern in CONTACT_PATTERNS:
        assert not pattern.search(scrubbed)
    assert "118 Broadway" not in scrubbed and UPWORK_PLACEHOLDER in scrubbed
    assert docs.UPWORK_PLACEHOLDER == UPWORK_PLACEHOLDER


def test_check_report_layout_round_trip() -> None:
    layout = LayoutReport(kit_state="absent", renders=3, pages=[PageOut(page=4, fill=0.55, sections=["Overview & Objectives"])],
                          repairs=[RepairOut(page=4, section="Overview & Objectives", rung="move_up", detail="Issues You Face moves up")],
                          declined=[], kinds_used=["investment"],
                          left=[LeftPage(page=7, fill=0.4, reason="no section follows; layout kit not ready")],
                          wording=[PlacedWording(rung="pull_line", section="Pricing", text="Build once.")])
    report = CheckReport(format="pdf", layout=layout)
    again = CheckReport.model_validate_json(report.model_dump_json())
    assert again.layout == layout and again.layout.repairs[0].kind is None
    assert json.loads(report.model_dump_json())["layout"]["left"] == [{"page": 7, "fill": 0.4, "reason": "no section follows; layout kit not ready", "scope": "body"}]
    assert CheckReport(format="docx").layout is None and json.loads(CheckReport(format="docx").model_dump_json())["layout"] is None
