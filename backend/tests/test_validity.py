"""Proposal validity (Settings, Proposals, Commercial): off by default. With a validity period set, a proposal is stamped
once, at its first persisted export, and its pricing ends on the sentence that states the date; a preview, an export
that is not persisted, a later export and a later change of the setting leave the stamp as it is (Unified Settings
step 5, Review Focus 5)."""

import shutil
import tempfile
from datetime import date
from pathlib import Path

import pytest

import app.services.document_service as docs_module
import app.services.gov_document_service as gov_docs
from app.core.config import get_settings
from app.models import Client, Proposal
from app.services import document_storage
from app.services.commercial import stamp_valid_until, validity_sentence
from tests.settings_fixtures import seed_hoyack_settings, with_commercial
from tests.test_gov import generate, seed, session  # noqa: F401  (session is a fixture)
from tests.test_msa_2026 import api, bound  # noqa: F401  (fixtures)

SENTENCE = "This proposal is valid until December 31, 2026."


def frozen(monkeypatch, day: date) -> None:
    """The exports' today is `day`."""
    class Today(date):
        @classmethod
        def today(cls):
            return day

    monkeypatch.setattr(docs_module, "date", Today)
    monkeypatch.setattr(gov_docs, "date", Today)


@pytest.fixture
def out(bound, monkeypatch):
    """The bound LMI proposal, exportable (its client's legal details filled), with the seeded settings row. PDFs render
    under tests/: snap Chromium cannot see pytest's private /tmp."""
    http, s, proposal, _draft, _ = bound
    directory = Path(tempfile.mkdtemp(prefix="validity-", dir=Path(__file__).resolve().parent))
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(directory))
    client = s.get(Client, proposal.client_id)
    client.entity_type, client.formation_jurisdiction, client.contact_title = "corporation", "Ohio", "President"
    s.add(client)
    s.commit()
    seed_hoyack_settings(s)
    frozen(monkeypatch, date(2026, 12, 1))
    yield http, s, proposal
    shutil.rmtree(directory, ignore_errors=True)


def markdown_of(s, proposal) -> str:
    document = docs_module.generate_markdown(s, proposal.id)
    return document_storage.resolve(document.storage_key).read_text(encoding="utf-8")


def test_validity_is_off_by_default_and_nothing_is_stamped(out) -> None:
    http, s, proposal = out
    text = markdown_of(s, proposal)
    docs_module.generate_docx(s, proposal.id)
    s.refresh(proposal)
    assert proposal.valid_until is None and validity_sentence(proposal) is None
    assert "valid until" not in text.lower()
    assert http.get(f"/api/v1/proposals/{proposal.id}").json()["valid_until"] is None


def test_first_persisted_export_stamps_and_prints(out) -> None:
    http, s, proposal = out
    with_commercial(s, validity_days=30)
    text = markdown_of(s, proposal)
    s.refresh(proposal)
    assert proposal.valid_until == date(2026, 12, 31)
    assert SENTENCE in text
    pricing = text.split("# Pricing", 1)[1]
    assert pricing.index(SENTENCE) > pricing.index("Payment terms:")  # the pricing's last paragraph
    assert http.get(f"/api/v1/proposals/{proposal.id}").json()["valid_until"] == "2026-12-31"


def test_docx_export_stamps_and_prints(out) -> None:
    from docx import Document

    _http, s, proposal = out
    with_commercial(s, validity_days=30)
    document = docs_module.generate_docx(s, proposal.id)
    s.refresh(proposal)
    assert proposal.valid_until == date(2026, 12, 31)
    assert SENTENCE in "\n".join(p.text for p in Document(document_storage.resolve(document.storage_key)).paragraphs)


def test_reexport_keeps_the_first_date(out, monkeypatch) -> None:
    _http, s, proposal = out
    with_commercial(s, validity_days=30)
    markdown_of(s, proposal)
    frozen(monkeypatch, date(2026, 12, 8))
    text = markdown_of(s, proposal)
    s.refresh(proposal)
    assert proposal.valid_until == date(2026, 12, 31) and SENTENCE in text


def test_preview_and_unpersisted_export_do_not_stamp(out) -> None:
    _http, s, proposal = out
    with_commercial(s, validity_days=30)
    html = docs_module.render_preview_html(s, proposal.id)
    docs_module.generate_markdown(s, proposal.id, persist=False)
    docs_module.generate_docx(s, proposal.id, persist=False)
    docs_module.generate_pdf(s, proposal.id, persist=False)
    s.refresh(proposal)
    assert proposal.valid_until is None and "valid until" not in html.lower()


def test_clearing_the_setting_keeps_existing_stamps(out) -> None:
    _http, s, proposal = out
    with_commercial(s, validity_days=30)
    markdown_of(s, proposal)
    with_commercial(s, validity_days=None)
    text = markdown_of(s, proposal)
    s.refresh(proposal)
    assert proposal.valid_until == date(2026, 12, 31) and SENTENCE in text


def blocked_at_the_gate(monkeypatch) -> None:
    """The export check finds one blocking finding, so an unforced export is refused at the gate (finish)."""
    from app.services.export_check import gate
    from app.services.export_check.model import CheckReport, Finding

    finding = Finding(id="test-block", severity="block", section="Pricing", message="blocked for the test")
    monkeypatch.setattr(gate, "run", lambda text, facts, severities: CheckReport(format=facts.format, findings=[finding]))


@pytest.mark.parametrize("generate_export", [docs_module.generate_markdown, docs_module.generate_docx])
def test_a_blocked_export_does_not_stamp(out, monkeypatch, generate_export) -> None:
    from app.services.export_check.model import ExportBlocked

    _http, s, proposal = out
    with_commercial(s, validity_days=30)
    blocked_at_the_gate(monkeypatch)
    with pytest.raises(ExportBlocked):
        generate_export(s, proposal.id)
    s.expire_all()
    assert s.get(Proposal, proposal.id).valid_until is None
    # Fixed a week later, the first export that is saved fixes the date from that day.
    from app.services.export_check import gate, runner

    monkeypatch.setattr(gate, "run", runner.run)
    frozen(monkeypatch, date(2026, 12, 8))
    text = markdown_of(s, proposal)
    s.refresh(proposal)
    assert proposal.valid_until == date(2027, 1, 7)
    assert "This proposal is valid until January 7, 2027." in text


def test_a_failed_render_does_not_stamp(out, monkeypatch) -> None:
    _http, s, proposal = out
    with_commercial(s, validity_days=30)

    def broken(*args, **kwargs):
        raise RuntimeError("render failed")

    monkeypatch.setattr(docs_module, "_write_markdown_file", broken)
    with pytest.raises(RuntimeError, match="render failed"):
        docs_module.generate_markdown(s, proposal.id)
    s.expire_all()
    assert s.get(Proposal, proposal.id).valid_until is None


def test_a_stamp_committed_before_the_failure_is_taken_back(out, monkeypatch) -> None:
    """A commit between the stamp and the failure saved the date; the failed export still clears it."""
    _http, s, proposal = out
    with_commercial(s, validity_days=30)

    def commits_then_fails(*args, **kwargs):
        s.commit()
        raise RuntimeError("render failed")

    monkeypatch.setattr(docs_module, "_write_markdown_file", commits_then_fails)
    with pytest.raises(RuntimeError):
        docs_module.generate_markdown(s, proposal.id)
    s.expire_all()
    assert s.get(Proposal, proposal.id).valid_until is None


def test_the_stamp_is_set_once_and_only_with_a_validity_period(db_session) -> None:
    client = Client(company_name="Acme")
    db_session.add(client)
    db_session.commit()
    proposal = Proposal(client_id=client.id, title="Stamp")
    db_session.add(proposal)
    db_session.commit()
    assert stamp_valid_until(db_session, proposal, today=date(2026, 12, 1)) is None
    with_commercial(db_session, validity_days=10)
    assert stamp_valid_until(db_session, proposal, today=date(2026, 12, 1)) == date(2026, 12, 11)
    with_commercial(db_session, validity_days=90)
    assert stamp_valid_until(db_session, proposal, today=date(2027, 1, 1)) == date(2026, 12, 11)
    db_session.refresh(proposal)
    assert proposal.valid_until == date(2026, 12, 11)
    assert validity_sentence(proposal) == "This proposal is valid until December 11, 2026."


# --- Gov ---------------------------------------------------------------------------------------------------------


def test_gov_cover_prints_valid_until_unless_the_bid_states_validity(session, monkeypatch) -> None:
    s = session
    seed_hoyack_settings(s)
    proposal = seed(s)
    _run, draft = generate(s, proposal)
    frozen(monkeypatch, date(2026, 12, 1))
    record = docs_module.generate_markdown(s, proposal.id, force=True)
    s.refresh(proposal)
    assert proposal.valid_until is None
    assert "Valid until" not in document_storage.resolve(record.storage_key).read_text()

    with_commercial(s, validity_days=30)
    preview = docs_module.render_preview_html(s, proposal.id)
    docs_module.generate_markdown(s, proposal.id, force=True, persist=False)
    s.refresh(proposal)
    assert proposal.valid_until is None and "Valid until" not in preview

    record = docs_module.generate_markdown(s, proposal.id, force=True)
    s.refresh(proposal)
    assert proposal.valid_until == date(2026, 12, 31)
    assert "Valid until: December 31, 2026" in document_storage.resolve(record.storage_key).read_text()

    stated = draft.model_copy(update={"bid_context": draft.bid_context.model_copy(update={"validity_period": "90 days"})})
    cover = gov_docs._cover(stated, proposal)
    assert "Offer validity: 90 days" in cover and not any(line.startswith("Valid until") for line in cover)


def test_a_blocked_gov_export_does_not_stamp(session, monkeypatch) -> None:
    from app.services.export_check.model import ExportBlocked

    s = session
    seed_hoyack_settings(s)
    proposal = seed(s)
    generate(s, proposal)
    frozen(monkeypatch, date(2026, 12, 1))
    with_commercial(s, validity_days=30)
    blocked_at_the_gate(monkeypatch)
    with pytest.raises(ExportBlocked):
        docs_module.generate_markdown(s, proposal.id)
    s.expire_all()
    assert s.get(Proposal, proposal.id).valid_until is None
