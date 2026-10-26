# backend/tests/test_export_check_gate.py
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlmodel import select

import app.services.document_service as docs_module
from app.models import Client, GeneratedDocument
from app.services.export_check import gate
from app.services.export_check.model import ExportBlocked, ExportFacts, ExportText, Section
from app.services.layout.report import LayoutReport

from tests.test_msa_2026 import TEMPLATE, add_unfillable_field, api, bound  # noqa: F401  (fixtures)


@pytest.fixture
def out(bound, tmp_path, monkeypatch):
    http, s, proposal, draft, _ = bound
    directory = tmp_path / "out"
    monkeypatch.setattr(docs_module, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
    return s, proposal, draft, directory


@pytest.fixture
def pdf_out(bound, monkeypatch):
    """Snap Chromium cannot see pytest's private /tmp, so PDF tests render under tests/ and clean up."""
    import shutil
    import tempfile
    from pathlib import Path

    http, s, proposal, draft, _ = bound
    directory = Path(tempfile.mkdtemp(prefix="pdf-out-", dir=Path(__file__).resolve().parent))
    monkeypatch.setattr(docs_module, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
    yield s, proposal, draft, directory
    shutil.rmtree(directory, ignore_errors=True)


def rows(s) -> list[GeneratedDocument]:
    return list(s.exec(select(GeneratedDocument)).all())


def complete(s, proposal) -> None:
    client = s.get(Client, proposal.client_id)
    client.entity_type, client.formation_jurisdiction, client.contact_title = "corporation", "Ohio", "President"
    s.add(client)
    s.commit()


def test_finish_attaches_the_layout_report(out) -> None:
    s, proposal, draft, directory = out
    complete(s, proposal)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "x.pdf"
    path.write_bytes(b"%PDF")
    layout = LayoutReport(kit_state="absent", renders=2, pages=[], repairs=[], declined=[], kinds_used=[], left=[], wording=[])
    kw = dict(proposal_id=proposal.id, fmt="pdf", path=path, filename="x.pdf", version="1.0",
              text=ExportText(sections=[Section("Pricing", "Pricing", "x")]), facts=ExportFacts(format="pdf"), force=False, persist=False)
    with_layout = gate.finish(s, document_id=uuid4(), layout=layout, **kw)
    assert json.loads(with_layout.check_report_json)["layout"] == layout.model_dump(mode="json")
    assert json.loads(gate.finish(s, document_id=uuid4(), **kw).check_report_json)["layout"] is None  # DOCX and Markdown exports


@pytest.mark.parametrize("generate", [docs_module.generate_markdown, docs_module.generate_docx])
def test_blocked_export_saves_nothing(out, generate, tmp_path) -> None:
    s, proposal, draft, directory = out
    add_unfillable_field(tmp_path / "MSA-2026.md")
    with pytest.raises(ExportBlocked) as caught:
        generate(s, proposal.id)
    assert "msa_missing" in {f.id for f in caught.value.report.blocking}
    assert rows(s) == [] and not any(directory.glob("*.*"))


def test_forced_export_records_the_override(out, tmp_path) -> None:
    s, proposal, draft, directory = out
    add_unfillable_field(tmp_path / "MSA-2026.md")
    record = docs_module.generate_docx(s, proposal.id, force=True)
    report = json.loads(record.check_report_json)
    assert report["forced"] is True and "msa_missing" in report["overridden"]
    assert len(rows(s)) == 1


def test_clean_export_has_only_warnings(out) -> None:
    s, proposal, draft, directory = out
    complete(s, proposal)
    record = docs_module.generate_markdown(s, proposal.id)
    report = json.loads(record.check_report_json)
    assert report["forced"] is False
    assert {f["severity"] for f in report["findings"]} <= {"warn"}
    assert "warranty_language" in {f["id"] for f in report["findings"]}  # the fixture's "30-day warranty"


def test_dry_run_persists_nothing(out, tmp_path) -> None:
    s, proposal, draft, directory = out
    add_unfillable_field(tmp_path / "MSA-2026.md")
    record = docs_module.generate_docx(s, proposal.id, persist=False, output_dir=tmp_path / "dry")
    assert rows(s) == [] and "msa_missing" in record.check_report_json


def test_blocked_pdf_leaves_no_files_or_rows(pdf_out, tmp_path) -> None:
    s, proposal, draft, directory = pdf_out
    add_unfillable_field(tmp_path / "MSA-2026.md")
    with pytest.raises(ExportBlocked):
        docs_module.generate_pdf(s, proposal.id)
    assert rows(s) == []
    assert not any(directory.glob("*.*")), sorted(p.name for p in directory.glob("*.*"))


def test_pdf_layout_spill_is_a_warning_not_an_error(pdf_out, monkeypatch) -> None:
    s, proposal, draft, directory = pdf_out
    complete(s, proposal)
    monkeypatch.setattr(docs_module, "_pdf_page_text", lambda _path: ["c", "t", "h", "Issues You Face", "x", "Solutions That Define Success"])
    record = docs_module.generate_pdf(s, proposal.id)
    assert "layout_overflow" in {f["id"] for f in json.loads(record.check_report_json)["findings"]}
    assert [r.format for r in rows(s)] == ["pdf"]


def test_gov_export_is_checked_blocked_and_forced(request) -> None:
    from tests.test_gov import generate, seed

    session = request.getfixturevalue("gov_session")
    proposal = seed(session)
    run, draft = generate(session, proposal)
    raw = json.loads(run.output_json)
    section = next(s for s in raw["sections"] if s.get("applicable", True))
    section["content"] = section["content"] + " Delivery date TBD."
    run.output_json = json.dumps(raw)
    session.add(run)
    session.commit()
    with pytest.raises(ExportBlocked) as caught:
        docs_module.generate_markdown(session, proposal.id)
    assert "placeholder" in {f.id for f in caught.value.report.blocking}
    record = docs_module.generate_markdown(session, proposal.id, force=True)
    assert json.loads(record.check_report_json)["forced"] is True


@pytest.fixture
def gov_session(monkeypatch, tmp_path):
    from tests.test_gov import session as gov_fixture

    yield from gov_fixture.__wrapped__(monkeypatch, tmp_path)
