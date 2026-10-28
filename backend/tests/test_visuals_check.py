# backend/tests/test_visuals_check.py
"""visual_unapproved: warns while a slot waits for a pick or is still generating; silent otherwise."""

import json

from app.services.export_check.checks import REGISTRY
from app.services.export_check.model import ExportFacts, ExportText, Section
from app.services.export_check.runner import run
from tests.visual_fixtures import add_candidate, place_all, visual_db  # noqa: F401
import app.services.document_service as docs

TEXT = ExportText(sections=[Section(heading="Pricing", top="Pricing", text="x")])


def _ids(record) -> list[str]:
    return [f["id"] for f in json.loads(record.check_report_json)["findings"]]


def test_registered_last_as_a_warning() -> None:
    assert list(REGISTRY)[-1] == "visual_unapproved" and REGISTRY["visual_unapproved"].default == "warn"


def test_pending_slots_are_named_by_label() -> None:
    report = run(TEXT, ExportFacts(format="pdf", visual_pending=["cover", "concept_2"]))
    finding = next(f for f in report.findings if f.id == "visual_unapproved")
    assert finding.severity == "warn" and "Cover, Concept 2" in finding.message and "Visuals panel" in finding.message


def test_severity_overrides() -> None:
    facts = ExportFacts(format="md", visual_pending=["cover"])
    assert run(TEXT, facts, {"visual_unapproved": "block"}).findings[-1].severity == "block"
    assert not [f for f in run(TEXT, facts, {"visual_unapproved": "off"}).findings if f.id == "visual_unapproved"]
    assert not [f for f in run(TEXT, ExportFacts(format="md")).findings if f.id == "visual_unapproved"]


def test_exports_warn_while_a_slot_waits_for_a_pick(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    assert "visual_unapproved" not in _ids(docs.generate_markdown(s, p.id, force=True, output_dir=visual_db.tmp_path / "a"))
    add_candidate(s, p.id, "cover")
    assert "visual_unapproved" in _ids(docs.generate_markdown(s, p.id, force=True, output_dir=visual_db.tmp_path / "b"))
    assert "visual_unapproved" in _ids(docs.generate_docx(s, p.id, force=True, output_dir=visual_db.tmp_path / "c"))


def test_placed_visuals_and_captions_pass_the_other_checks(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    place_all(s, p)
    ids = _ids(docs.generate_markdown(s, p.id, force=True, output_dir=visual_db.tmp_path / "d"))
    assert "visual_unapproved" not in ids and "raw_markdown" not in ids


def test_export_counts_the_ready_candidates(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    add_candidate(s, p.id, "cover")
    add_candidate(s, p.id, "cover")
    record = docs.generate_markdown(s, p.id, force=True, output_dir=visual_db.tmp_path / "count")
    finding = next(f for f in json.loads(record.check_report_json)["findings"] if f["id"] == "visual_unapproved")
    assert "Cover: 2 candidates ready, none picked" in finding["message"]
