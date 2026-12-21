"""The same ordered contracts, frozen only by a successful export, across all formats."""
from pathlib import Path

import pytest
from docx import Document

from app.models import Client, ContractTemplate
from app.services import document_service as docs
from app.services import proposal_contracts as contracts
from app.services.export_check.model import ExportBlocked
from tests.settings_fixtures import ACME, make_proposal


@pytest.fixture
def bid(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(docs.get_settings(), "storage_bucket", "")
    monkeypatch.setattr(docs.get_settings(), "generated_documents_dir", str(tmp_path))
    proposal = make_proposal(db_session, ACME)
    entries = [
        ContractTemplate(organization_id=ACME, title=title, kind=kind, filename=title + ".md", body_markdown=body)
        for title, kind, body in [
            ("Privacy Terms", "nda", "# **privacy terms**\n\nFor {{client_legal_name}}.\n\n24. Preserve data."),
            ("Consulting Terms", "msa", "Other terms.\n\n## Duties\n\nMaintain confidentiality."),
        ]
    ]
    db_session.add_all(entries)
    db_session.flush()
    contracts.set_contracts(db_session, proposal, [item.id for item in entries])
    db_session.commit()
    return proposal, entries


def test_contracts_in_markdown_and_preview(bid, db_session, tmp_path):
    proposal, _ = bid
    client = db_session.get(Client, proposal.client_id)
    md = docs._render_markdown(proposal, client, [], None, None, tmp_path)
    assert md.index("# Privacy Terms") < md.index("# Consulting Terms")
    assert md.lower().count("privacy terms") == 2  # TOC and heading
    assert "For Acme." in md
    assert docs._toc_items(proposal)[-2:] == ["Privacy Terms", "Consulting Terms"]
    html = docs.render_preview_html(db_session, proposal.id)
    assert html.index("Privacy Terms") < html.index("Consulting Terms")
    assert html.count('<section class="msa density-legal"') >= 2
    assert '<ol start="24">' in html
    assert all(row.body_snapshot is None for row, _ in contracts.rows(db_session, proposal))


def test_nda_alone_changes_preview_and_prints_in_word(bid, db_session, tmp_path):
    from app.services import preview_cache

    proposal, (nda, _) = bid
    contracts.set_contracts(db_session, proposal, [nda.id])
    db_session.commit()
    assert proposal.msa_template == "none"
    before = preview_cache._contract_rows(db_session, proposal)
    nda.body_markdown = "New text."
    db_session.commit()
    assert before != preview_cache._contract_rows(db_session, proposal)
    doc = docs.generate_docx(db_session, proposal.id, force=True, output_dir=tmp_path)
    lines = [p.text for p in Document(next(tmp_path.rglob(doc.filename))).paragraphs]
    assert "Privacy Terms" in lines and "New text." in lines
    assert "Consulting Terms" not in lines
    assert contracts.rows(db_session, proposal)[0][0].body_snapshot == nda.body_markdown


def test_dry_blocked_saved_and_refreshed(bid, db_session, tmp_path):
    proposal, (nda, msa) = bid
    nda.body_markdown = "Unfilled {{unknown_field}}."
    db_session.commit()

    def render(**kwargs):
        doc = docs.generate_markdown(db_session, proposal.id, output_dir=tmp_path, **kwargs)
        return Path(next(tmp_path.rglob(doc.filename))).read_text()

    render(persist=False)
    with pytest.raises(ExportBlocked) as err:
        render()
    assert any(f.section == nda.title and "unknown_field" in f.message for f in err.value.report.blocking)
    assert all(row.body_snapshot is None for row, _ in contracts.rows(db_session, proposal))
    render(force=True)
    nda.body_markdown = "Brand new."
    nda.version += 1
    db_session.commit()
    assert "Unfilled" in render(force=True)
    assert contracts.read(db_session, proposal).items[0].outdated
    contracts.set_contracts(db_session, proposal, [nda.id, msa.id], refresh=[nda.id])
    db_session.commit()
    assert "Brand new." in render(force=True)
    assert contracts.read(db_session, proposal).items[0].snapshot_version == 2


def test_schedules_are_bound_only_once(bid, db_session):
    proposal, entries = bid
    for entry in entries:
        entry.body_markdown = "{{sow_schedule_milestones_and_responsibilities}}"
    db_session.commit()
    assert docs._schedules_bound(proposal)
    assert list(docs._contract_sections(proposal, None, None))[1][1].endswith("The schedules are set out in Privacy Terms.")


def test_contract_checks_and_authored_boundaries():
    from app.services.export_check import extract
    from app.services.export_check.model import ExportFacts
    from app.services.export_check.runner import run

    text = extract.from_markdown("# Overview\nWe warrant $5,000.\n# Privacy Terms\n# Article 1\nWe warrant $5,000.")
    facts = ExportFacts(format="md", contract_titles=["Privacy Terms"],
                        contract_gaps=[("Privacy Terms", ["law"], ["client_entity_type"])])
    report = run(text, facts, {"msa_missing": "warn"})
    assert [f.section for f in report.findings if f.id == "stray_dollars"] == ["Overview"]
    assert [f.message for f in report.findings if f.id == "msa_missing"] == ["Privacy Terms: field 'law' has no value"]
    assert [f.section for f in report.findings if f.id == "msa_placeholder"] == ["Privacy Terms"]
    assert not any(f.id == "msa_missing" for f in report.blocking)


def test_failed_publication_does_not_freeze(bid, db_session, tmp_path, monkeypatch):
    proposal, _ = bid

    def unavailable(path):
        raise OSError("Storage unavailable")

    monkeypatch.setattr(docs.file_store, "publish", unavailable)
    with pytest.raises(OSError, match="Storage unavailable"):
        docs.generate_markdown(db_session, proposal.id, output_dir=tmp_path, force=True)
    db_session.commit()
    assert all(row.body_snapshot is None for row, _ in contracts.rows(db_session, proposal))


def test_contracts_have_no_numbers_or_layout_budget(bid, db_session, tmp_path):
    proposal, _ = bid
    headings = docs._contract_headings(proposal)
    numbers = docs.design_tokens.numbered_sections(
        docs._toc_items(proposal), msa_heading=docs.MSA_SECTION_HEADING, contract_headings=headings)
    assert numbers["Pricing"] > 0
    assert all(numbers[name] is None for name in headings)
    sections = docs._section_texts("# Executive Summary\nA\n# Privacy Terms\nB\n# Pricing\nC", set(), headings)
    assert sections == {"Executive Summary": "A"}


def test_removing_all_contracts_removes_toc_and_legal_sections(bid, db_session):
    proposal, _ = bid
    contracts.set_contracts(db_session, proposal, [])
    db_session.commit()
    html = docs.render_preview_html(db_session, proposal.id)
    assert all(title not in html for title in ("Privacy Terms", "Consulting Terms", "Master Services Agreement"))
    assert '<section class="msa density-legal">' not in html
