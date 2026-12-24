"""Proposal validity (Settings, Proposals, Commercial): off by default. With a validity period set, a proposal is stamped
once, at its first persisted export, and its pricing ends on the sentence that states the date; a preview, an export
that is not persisted, a later export and a later change of the setting leave the stamp as it is (Unified Settings
step 5, Review Focus 5)."""

import json
import re
import shutil
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlmodel import select

import app.services.document_service as docs_module
import app.services.gov_document_service as gov_docs
from app.core.config import get_settings
from app.models import Client, Proposal
from app.models.org_settings import OrgSettingsRow
from app.schemas.org_settings import CommercialSettings
from app.services import commercial, document_storage
from app.services.commercial import stamp_valid_until, validity_sentence
from app.services.offers import OfferRefused
from app.services.settings_store import Actor, get_org_settings, write_group
from tests.settings_fixtures import seed_hoyack_settings, with_commercial
from tests.test_gov import generate, seed, session  # noqa: F401  (session is a fixture)
from tests.test_msa_2026 import api, bound  # noqa: F401  (fixtures)

SENTENCE = "This proposal is valid until December 31, 2026."


def frozen_at(monkeypatch, moment: datetime) -> None:
    """It is `moment`; the server keeps UTC, as the image does."""
    class Today(date):
        @classmethod
        def today(cls):
            return moment.astimezone(timezone.utc).date()

    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment.astimezone(timezone.utc).replace(tzinfo=None)

    monkeypatch.setattr(commercial, "date", Today)
    monkeypatch.setattr(commercial, "datetime", Now)


def frozen(monkeypatch, day: date) -> None:
    """The exports' today is `day`: late enough that the day before has ended everywhere."""
    frozen_at(monkeypatch, datetime(day.year, day.month, day.day, 23, tzinfo=timezone.utc))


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

# --- Three modes (17-11 release 1) -------------------------------------------------------------------------------


def choose(http, proposal, **validity):
    return http.patch(f"/api/v1/proposals/{proposal.id}", json={"validity": validity})


def test_a_chosen_date_is_printed_kept_and_refused_once_it_passed(out, monkeypatch) -> None:
    http, s, proposal = out
    with_commercial(s, validity_days=30)
    answer = choose(http, proposal, mode="date", until="2026-12-10")
    assert answer.status_code == 200, answer.text
    assert (answer.json()["validity_mode"], answer.json()["valid_until"], answer.json()["expired"]) == (
        "date", "2026-12-10", False)
    s.expire_all()
    assert "valid until December 10, 2026" in docs_module.render_preview_html(s, proposal.id)
    frozen(monkeypatch, date(2026, 12, 10))
    docs_module.generate_markdown(s, proposal.id, force=True)  # the last day counts whole
    frozen(monkeypatch, date(2026, 12, 11))
    with pytest.raises(OfferRefused, match="This proposal expired on December 10, 2026. Choose a new date or remove it."):
        docs_module.generate_markdown(s, proposal.id, force=True)
    s.expire_all()
    assert (proposal.valid_until, proposal.validity_mode) == (date(2026, 12, 10), "date")  # never cleared
    refused = http.post(f"/api/v1/proposals/{proposal.id}/documents/markdown?force=true")
    assert refused.status_code == 409 and refused.json() == {
        "detail": "This proposal expired on December 10, 2026. Choose a new date or remove it.", "code": "proposal_expired"}


def test_no_expiration_is_never_stamped_and_the_default_starts_again(out) -> None:
    http, s, proposal = out
    with_commercial(s, validity_days=30)
    assert choose(http, proposal, mode="off").json()["planned_valid_until"] is None
    s.expire_all()
    docs_module.generate_markdown(s, proposal.id, force=True)
    assert proposal.valid_until is None and "valid until" not in markdown_of(s, proposal)
    assert choose(http, proposal, mode="default").json()["planned_valid_until"] == "2026-12-31"
    with_commercial(s, validity_off=True)  # the switch keeps the days
    assert get_org_settings(s, proposal).commercial.validity_days == 30
    assert http.get(f"/api/v1/proposals/{proposal.id}").json()["planned_valid_until"] is None


def test_a_date_waits_for_the_review_and_needs_a_day_to_come(out, monkeypatch) -> None:
    http, _s, proposal = out
    assert choose(http, proposal, mode="date").status_code == 422
    assert choose(http, proposal, mode="date", until="2026-11-30").json()["detail"] == "Choose today or a later date."

    def reviewing(session, proposal_id):
        raise ValueError("review in progress")

    monkeypatch.setattr("app.api.routes.proposals.delivery_guard", reviewing)
    assert choose(http, proposal, mode="off").status_code == 409


def test_a_marketplace_proposal_states_no_date(out) -> None:
    http, s, proposal = out
    with_commercial(s, validity_days=30)
    proposal.upwork_safe = True
    s.add(proposal)
    s.commit()
    assert choose(http, proposal, mode="date", until="2026-12-10").status_code == 422
    assert stamp_valid_until(s, proposal, today=date(2026, 12, 1)) is None
    proposal.valid_until = date(2026, 12, 10)  # stamped before the mark was set
    assert validity_sentence(proposal) is None


def test_a_passed_default_date_warns_and_still_exports(out, monkeypatch) -> None:
    http, s, proposal = out
    with_commercial(s, validity_days=30)
    docs_module.generate_markdown(s, proposal.id, force=True)
    frozen(monkeypatch, date(2027, 1, 5))
    record = docs_module.generate_markdown(s, proposal.id, force=True)
    findings = [f for f in json.loads(record.check_report_json)["findings"] if f["id"] == "proposal_expired"]
    assert [f["severity"] for f in findings] == ["warn"]
    assert http.get(f"/api/v1/proposals/{proposal.id}").json()["expired"] is True


def test_the_contract_states_the_date(out) -> None:
    _http, s, proposal = out
    from app.schemas.proposal_writer import ProposalDraft
    from app.services.msa_fields import _sow_values
    draft = ProposalDraft(overview_objectives="", issues_you_face="", solutions_that_define_success="", pricing="",
                          executive_summary="", scope_limitations=[], adversarial_estimate_notes=[])
    assert not any("valid until" in text for text in _sow_values(proposal, draft, {}).values())
    proposal.valid_until = date(2026, 12, 31)
    assert _sow_values(proposal, draft, {})["sow_fees_rates_and_payment_terms"].endswith(SENTENCE)


def test_the_workspace_zone_decides_the_day_and_defaults_are_not_stored(out, monkeypatch) -> None:
    _http, s, proposal = out
    stored = s.exec(select(OrgSettingsRow)).first().settings["commercial"]
    assert not {"validity_off", "time_zone"} & set(stored)
    with_commercial(s, time_zone="America/Chicago")

    class Evening(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(commercial, "datetime", Evening)
    assert commercial.workspace_today(s, proposal) == date(2026, 12, 1)


def test_an_older_app_that_saves_the_group_keeps_the_new_settings(out) -> None:
    _http, s, proposal = out
    with_commercial(s, validity_off=True)
    current = get_org_settings(s, proposal).commercial.model_dump(mode="json")
    older = CommercialSettings.model_validate({key: value for key, value in current.items()
                                               if key not in ("validity_off", "time_zone")} | {"validity_days": 14})
    write_group(s, proposal.organization_id, "commercial", older, expected_version=None,
                actor=Actor("sam", "Sam"))
    after = get_org_settings(s, proposal).commercial
    assert (after.validity_off, after.validity_days) == (True, 14)


# --- The review of 2026-12-24 -------------------------------------------------------------------------------------


def test_without_a_time_zone_the_last_day_is_not_cut_short(out, monkeypatch) -> None:
    """7 pm on December 10 in Chicago is December 11 on the server. Nobody told it where the workspace is."""
    http, s, proposal = out
    frozen_at(monkeypatch, datetime(2026, 12, 11, 1, tzinfo=timezone.utc))
    answer = choose(http, proposal, mode="date", until="2026-12-10")
    assert answer.status_code == 200, answer.text
    assert answer.json()["expired"] is False
    s.expire_all()
    assert "valid until December 10, 2026" in markdown_of(s, proposal)
    frozen_at(monkeypatch, datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc))  # December 10 has ended everywhere
    with pytest.raises(OfferRefused):
        docs_module.generate_markdown(s, proposal.id, force=True)
    assert http.get(f"/api/v1/proposals/{proposal.id}").json()["expired"] is True
    assert choose(http, proposal, mode="date", until="2026-12-09").status_code == 422


def test_with_a_time_zone_the_last_day_ends_there(out, monkeypatch) -> None:
    http, s, proposal = out
    with_commercial(s, time_zone="America/Chicago")
    frozen_at(monkeypatch, datetime(2026, 12, 11, 5, 30, tzinfo=timezone.utc))  # 11:30 pm on December 10
    assert choose(http, proposal, mode="date", until="2026-12-10").json()["expired"] is False
    s.expire_all()
    docs_module.generate_markdown(s, proposal.id, force=True)
    frozen_at(monkeypatch, datetime(2026, 12, 11, 6, 30, tzinfo=timezone.utc))
    with pytest.raises(OfferRefused):
        docs_module.generate_markdown(s, proposal.id, force=True)


def test_a_passed_default_date_warns_after_the_last_day_ended_everywhere(out, monkeypatch) -> None:
    _http, s, proposal = out
    with_commercial(s, validity_days=9)
    docs_module.generate_markdown(s, proposal.id, force=True)  # December 10
    for hour, warned in ((1, []), (13, ["proposal_expired"])):
        frozen_at(monkeypatch, datetime(2026, 12, 11, hour, tzinfo=timezone.utc))
        record = docs_module.generate_markdown(s, proposal.id, force=True)
        assert [f["id"] for f in json.loads(record.check_report_json)["findings"] if f["id"] == "proposal_expired"] == warned


def test_a_list_reads_the_settings_once(out, monkeypatch) -> None:
    from app.services import settings_store

    http, s, proposal = out
    with_commercial(s, validity_days=30, time_zone="America/Chicago")
    reads: list[int] = []
    row = settings_store._row
    monkeypatch.setattr(settings_store, "_row", lambda *args: (reads.append(1), row(*args))[1])

    def listed() -> tuple[int, int]:
        reads.clear()
        rows = http.get("/api/v1/proposals").json()
        assert all(item["planned_valid_until"] == "2026-12-31" for item in rows)
        return len(rows), len(reads)

    _, one = listed()
    s.add_all([Proposal(client_id=proposal.client_id, title=f"More {number}") for number in range(5)])
    s.commit()
    count, many = listed()
    assert count >= 6 and many == one


def test_the_zone_list_is_read_once(out, monkeypatch) -> None:
    """available_timezones walks the zone files: 7 ms on every read of the settings."""
    from app.schemas import org_settings

    _http, s, proposal = out
    with_commercial(s, time_zone="America/Chicago")
    walks: list[int] = []
    monkeypatch.setattr(org_settings, "available_timezones", lambda: walks.append(1) or {"America/Chicago"})
    for _ in range(3):
        assert get_org_settings(s, proposal).commercial.time_zone == "America/Chicago"
    assert walks == []


def test_a_stored_zone_the_server_does_not_know_reads_as_none_and_stays(out) -> None:
    """An image without the zone's data must not lock the workspace out of its settings."""
    from pydantic import ValidationError

    http, s, proposal = out
    with_commercial(s, time_zone="America/Chicago")
    row = s.exec(select(OrgSettingsRow)).first()
    row.settings = {**row.settings, "commercial": {**row.settings["commercial"], "time_zone": "Mars/Base"}}
    s.add(row)
    s.commit()
    assert get_org_settings(s, proposal).commercial.time_zone is None
    assert commercial.workspace_today(s, proposal) == date(2026, 12, 1)
    assert http.get(f"/api/v1/proposals/{proposal.id}").status_code == 200
    with_commercial(s, validity_days=14)  # another setting is saved: the zone is still stored
    assert s.exec(select(OrgSettingsRow)).first().settings["commercial"]["time_zone"] == "Mars/Base"
    with_commercial(s, time_zone="America/Denver")
    assert get_org_settings(s, proposal).commercial.time_zone == "America/Denver"
    with pytest.raises(ValidationError, match="Choose a time zone from the list"):
        with_commercial(s, time_zone="Mars/Base")


def test_a_dry_run_names_a_passed_chosen_date(out, monkeypatch) -> None:
    http, s, proposal = out
    choose(http, proposal, mode="date", until="2026-12-10")
    frozen(monkeypatch, date(2026, 12, 11))
    s.expire_all()
    report = http.post(f"/api/v1/proposals/{proposal.id}/documents/check?format=markdown").json()
    [finding] = [f for f in report["findings"] if f["id"] == "proposal_expired"]
    assert finding["message"].startswith("This proposal expired on December 10, 2026. Choose a new date or remove it")


def test_the_default_again_on_a_passed_default_date_starts_over(out, monkeypatch) -> None:
    http, s, proposal = out
    with_commercial(s, validity_days=30)
    docs_module.generate_markdown(s, proposal.id, force=True)
    same = choose(http, proposal, mode="default").json()  # still valid: the first export's date stays
    assert same["valid_until"] == "2026-12-31"
    frozen(monkeypatch, date(2027, 1, 5))
    again = choose(http, proposal, mode="default").json()
    assert (again["valid_until"], again["planned_valid_until"], again["expired"]) == (None, "2027-02-04", False)


def test_a_mark_and_a_date_sent_together_are_judged_together(out) -> None:
    http, s, proposal = out
    url = f"/api/v1/proposals/{proposal.id}"
    date_too = {"validity": {"mode": "date", "until": "2026-12-10"}}
    assert http.patch(url, json={"upwork_safe": True, **date_too}).status_code == 422
    assert http.patch(url, json={"upwork_safe": True}).status_code == 200
    cleared = http.patch(url, json={"upwork_safe": False, **date_too})
    assert cleared.status_code == 200 and cleared.json()["valid_until"] == "2026-12-10"


def test_a_bid_with_its_own_offer_validity_has_no_date_of_ours(session, monkeypatch) -> None:
    from app.services.offering_binding import read_with_offering

    s = session
    seed_hoyack_settings(s)
    proposal = seed(s)
    generate(s, proposal)
    with_commercial(s, validity_days=30)
    frozen(monkeypatch, date(2026, 12, 1))
    context = json.loads(proposal.bid_context_json or "{}")
    proposal.bid_context_json = json.dumps({**context, "validity_period": "90 days"})
    s.add(proposal)
    s.commit()
    assert read_with_offering(s, proposal).planned_valid_until is None
    generate(s, proposal)  # the bid now prints its 90 days
    docs_module.generate_markdown(s, proposal.id, force=True)
    s.refresh(proposal)
    assert proposal.valid_until is None
    proposal.valid_until = date(2026, 11, 1)  # stamped before the bid stated its own
    s.add(proposal)
    s.commit()
    assert read_with_offering(s, proposal).expired is False


def test_the_warning_follows_what_the_bids_file_prints(session, monkeypatch) -> None:
    """"90 days" added without a new draft: the file still prints our date, so the check still warns that it passed."""
    s = session
    seed_hoyack_settings(s)
    proposal = seed(s)
    generate(s, proposal)
    with_commercial(s, validity_days=30)
    frozen(monkeypatch, date(2026, 12, 1))
    docs_module.generate_markdown(s, proposal.id, force=True)
    context = json.loads(proposal.bid_context_json or "{}")
    proposal.bid_context_json = json.dumps({**context, "validity_period": "90 days"})
    s.add(proposal)
    s.commit()
    frozen(monkeypatch, date(2027, 1, 5))
    record = docs_module.generate_markdown(s, proposal.id, force=True)
    assert "Valid until: December 31, 2026" in document_storage.resolve(record.storage_key).read_text()
    assert "proposal_expired" in [f["id"] for f in json.loads(record.check_report_json)["findings"]]


# --- The walk of 2026-12-24 ---------------------------------------------------------------------------------------


def days_of(s, proposal) -> list[str]:
    """The day each file and the preview say they were prepared, then the day of the version history."""
    from docx import Document

    word = Document(document_storage.resolve(docs_module.generate_docx(s, proposal.id, force=True).storage_key))
    paragraphs = "\n".join(p.text for p in word.paragraphs)
    markdown, preview = markdown_of(s, proposal), docs_module.render_preview_html(s, proposal.id)
    prepared = [re.search(r"Prepared (\w+ \d+, \d{4})", text).group(1) for text in (markdown, preview, paragraphs)]
    history = [re.search(r"\| ([\d/]+) \| 1.0 \|", markdown).group(1), re.search(r"<td>([\d/]+)</td>", preview).group(1),
               next(table.rows[1].cells[0].text for table in word.tables if table.rows[0].cells[0].text == "Date")]
    assert len(set(prepared)) == len(set(history)) == 1, (prepared, history)
    return [prepared[0], history[0]]


@pytest.mark.parametrize("zone, prepared", [
    (None, ["December 10, 2026", "12/10/2026"]),            # it is still December 10 where the person is
    ("Asia/Tokyo", ["December 11, 2026", "12/11/2026"]),    # their own day, as before
    ("America/Chicago", ["December 10, 2026", "12/10/2026"]),
])
def test_a_file_is_never_prepared_after_its_own_last_valid_day(out, monkeypatch, zone, prepared) -> None:
    http, s, proposal = out
    with_commercial(s, validity_days=9)
    docs_module.generate_markdown(s, proposal.id, force=True)  # December 10
    with_commercial(s, time_zone=zone)
    frozen_at(monkeypatch, datetime(2026, 12, 11, 1, tzinfo=timezone.utc))  # 7 pm on December 10 in Chicago
    assert days_of(s, proposal) == prepared
    s.refresh(proposal)
    assert proposal.valid_until == date(2026, 12, 10)


@pytest.mark.parametrize("hour, prepared", [(0, 10), (11, 10), (12, 11), (18, 11), (23, 11)])
def test_the_day_is_the_true_one_once_the_last_day_has_ended_everywhere(out, monkeypatch, hour, prepared) -> None:
    http, s, proposal = out
    with_commercial(s, validity_days=9)
    docs_module.generate_markdown(s, proposal.id, force=True)  # December 10
    frozen_at(monkeypatch, datetime(2026, 12, 11, hour, 30, tzinfo=timezone.utc))
    assert days_of(s, proposal) == [f"December {prepared}, 2026", f"12/{prepared}/2026"]


@pytest.mark.parametrize("until", ["2026-12-11", "2026-12-12", None])
def test_any_other_day_states_the_servers_day(out, monkeypatch, until) -> None:
    http, s, proposal = out
    frozen_at(monkeypatch, datetime(2026, 12, 11, 1, tzinfo=timezone.utc))
    if until:
        assert choose(http, proposal, mode="date", until=until).status_code == 200
        s.expire_all()
    assert days_of(s, proposal) == ["December 11, 2026", "12/11/2026"]


def test_the_pdf_states_the_same_day(out, monkeypatch) -> None:
    http, s, proposal = out
    frozen_at(monkeypatch, datetime(2026, 12, 11, 1, tzinfo=timezone.utc))
    choose(http, proposal, mode="date", until="2026-12-10")
    s.expire_all()
    pages = []
    monkeypatch.setattr(docs_module, "_render_html_to_pdf", lambda page, path, *_, **__: pages.append(Path(page).read_text()) or 1 / 0)
    with pytest.raises(ZeroDivisionError):
        docs_module.generate_pdf(s, proposal.id, force=True)
    assert "Prepared December 10, 2026" in pages[0] and "Prepared December 11" not in pages[0]


def dated(bid, proposal) -> str:
    return re.search(r"^Date: (\S+) \|", "\n".join(gov_docs._cover(bid, proposal)), re.M).group(1)


@pytest.mark.parametrize("zone, hour, day", [
    (None, 1, "2026-12-10"),               # 7 pm on December 10 in Chicago: it is still that day there
    (None, 20, "2026-12-11"),              # December 10 has ended everywhere
    ("America/Chicago", 1, "2026-12-10"),  # their own day
    ("Asia/Tokyo", 1, "2026-12-11"),
])
def test_a_bid_is_dated_the_day_it_was_written(session, monkeypatch, zone, hour, day) -> None:
    s = session
    seed_hoyack_settings(s)
    with_commercial(s, time_zone=zone)
    proposal = seed(s)
    frozen_at(monkeypatch, datetime(2026, 12, 11, hour, tzinfo=timezone.utc))
    _run, draft = generate(s, proposal)
    proposal.valid_until = date(2026, 12, 10)
    s.commit()
    assert dated(draft, proposal) == day
    frozen(monkeypatch, date(2026, 12, 20))  # an export later on does not change it
    assert dated(draft, proposal) == day


def test_a_bid_moves_its_day_for_no_other_reason(session, monkeypatch) -> None:
    s = session
    seed_hoyack_settings(s)
    proposal = seed(s)
    frozen_at(monkeypatch, datetime(2026, 12, 11, 1, tzinfo=timezone.utc))
    _run, draft = generate(s, proposal)
    proposal.valid_until = date(2026, 12, 10)
    s.commit()
    assert dated(draft, proposal) == "2026-12-10"
    own = draft.model_copy(update={"bid_context": draft.bid_context.model_copy(update={"validity_period": "90 days"})})
    older = draft.model_copy(update={"cover": {key: value for key, value in draft.cover.items() if key != "open_day"}})
    assert dated(own, proposal) == dated(older, proposal) == "2026-12-11"
    proposal.valid_until = date(2026, 12, 9)
    assert dated(draft, proposal) == "2026-12-11"
    proposal.valid_until = date(2026, 12, 10)
    with_commercial(s, time_zone="America/Chicago")
    assert dated(draft, proposal) == "2026-12-11"


@pytest.mark.parametrize("off", [{"validity_days": None}, {"validity_days": 14, "validity_off": True}])
def test_a_passed_date_starts_again_from_today_with_the_days_setting_off(out, monkeypatch, off) -> None:
    """The page sends the day itself (30 days from today): that needs no days in the settings."""
    http, s, proposal = out
    with_commercial(s, **off)
    choose(http, proposal, mode="date", until="2026-12-10")
    frozen(monkeypatch, date(2026, 12, 20))
    url = f"/api/v1/proposals/{proposal.id}/documents/markdown?force=true"
    assert http.post(url).json()["code"] == "proposal_expired"
    answer = choose(http, proposal, mode="date", until="2027-01-19")
    assert answer.status_code == 200 and (answer.json()["valid_until"], answer.json()["expired"]) == ("2027-01-19", False)
    assert http.post(url).status_code == 200
    s.expire_all()
    assert "valid until January 19, 2027" in markdown_of(s, proposal)
