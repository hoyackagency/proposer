from decimal import Decimal

import pytest

import app.services.document_service as docs
from app.models import Client
from app.services.engine_runs import service
from tests.engine_run_fixtures import synthetic_input
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401


@pytest.fixture
def offered(bound):
    http, s, proposal, draft, tmp_path = bound
    client = s.get(Client, proposal.client_id)
    client.entity_type, client.formation_jurisdiction, client.contact_title = "corporation", "Ohio", "President"
    s.add(client); s.commit()
    run = service.create_run(s, proposal.id, synthetic_input(resources_max=3))
    service.adopt(s, proposal.id, run.id)
    service.set_offer(s, proposal.id, run.id, "R2@30")
    s.refresh(proposal)
    return s, proposal, run, tmp_path


def markdown(s, proposal, tmp_path) -> str:
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "out")
    return open(tmp_path / "out" / record.storage_key, encoding="utf-8").read()


def fee(run, row_id="R2@30") -> str:
    row = next(r for r in run.outputs["client"]["menu"] if r["row_id"] == row_id)
    return f"${Decimal(row['fee']):,.2f}"


def test_pricing_and_sow_render_from_the_offer(offered) -> None:
    s, proposal, run, tmp_path = offered
    text = markdown(s, proposal, tmp_path)
    body, contract = text.split("# **Master Services Agreement**", 1)[0], text.split("## **Fees and Payment**")[1].split("## **Support and Maintenance**")[0]
    assert fee(run) in body and "Other team sizes" in body and "| M1 | 10 | $1,600 |" not in text
    assert fee(run) in contract and "Other team sizes" not in contract
    assert "Final completion" in text.split("## **Schedule and Responsibilities**")[1].split("## **Fees and Payment**")[0]


def test_export_check_reads_the_engine_total(offered) -> None:
    s, proposal, run, tmp_path = offered
    record = docs.generate_markdown(s, proposal.id, output_dir=tmp_path / "out")  # no force: must not block on totals
    assert "total_mismatch" not in record.check_report_json


def test_no_offer_keeps_the_draft_pricing(bound) -> None:
    http, s, proposal, draft, tmp_path = bound
    assert "| M1 | 10 | $1,600 |" in markdown(s, proposal, tmp_path)


def stamp(monkeypatch, run) -> None:
    """The stored draft was written from this run's offer (run_proposal_writer stamps engine_run_id)."""
    real = docs.latest_proposal_draft
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda *a: real(*a).model_copy(update={"engine_run_id": str(run.id)}))


def test_new_adoption_without_offer_falls_back_and_blocks(offered, monkeypatch) -> None:
    from app.services.export_check.model import ExportBlocked

    s, proposal, run, tmp_path = offered
    stamp(monkeypatch, run)
    other = service.create_run(s, proposal.id, synthetic_input(resources_max=3))
    service.adopt(s, proposal.id, other.id)  # clears the offer
    s.refresh(proposal)
    assert proposal.engine_offer is None
    with pytest.raises(ExportBlocked) as caught:  # no force: the draft's own pricing must never ship silently
        docs.generate_markdown(s, proposal.id, output_dir=tmp_path / "out")
    stale = [f for f in caught.value.report.blocking if f.id == "engine_stale"]
    assert stale and "no longer set" in stale[0].message
    assert "| M1 | 10 | $1,600 |" in markdown(s, proposal, tmp_path) and fee(run) not in markdown(s, proposal, tmp_path)


def test_unstamped_draft_without_offer_is_not_stale(bound) -> None:
    http, s, proposal, draft, tmp_path = bound
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "out")
    assert "engine_stale" not in record.check_report_json


def test_offer_status_endpoint_reports_the_stamped_draft(offered, bound, monkeypatch) -> None:
    s, proposal, run, tmp_path = offered
    http = bound[0]
    stamp(monkeypatch, run)
    assert http.get(f"/api/v1/proposals/{proposal.id}/engine-offer").json()["stale_reason"] is None
    proposal.engine_offer_json = None
    s.add(proposal); s.commit()
    assert "no longer set" in http.get(f"/api/v1/proposals/{proposal.id}/engine-offer").json()["stale_reason"]


def test_upwork_safe_offer_keeps_clause_and_scrubs(offered, monkeypatch) -> None:
    s, proposal, run, tmp_path = offered
    proposal.upwork_safe = True
    s.add(proposal); s.commit()
    rerun = service.create_run(s, proposal.id, synthetic_input(resources_max=3))
    service.adopt(s, proposal.id, rerun.id)
    service.set_offer(s, proposal.id, rerun.id, "R2@30")
    s.refresh(proposal)
    real = docs.latest_proposal_draft
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda *a: real(*a).model_copy(update={"milestone_scope": {"M1": "Contact scrub.me@example.com"}}))
    text = markdown(s, proposal, tmp_path)
    assert fee(rerun) in text and "Upwork" in text.split("## **Fees and Payment**")[1]
    assert "Contact " in text and "scrub.me@example.com" not in text


def test_docx_carries_the_engine_pricing(offered) -> None:
    from app.services.export_check.extract import from_docx

    s, proposal, run, tmp_path = offered
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / "docx")
    assert any(fee(run) in section.text for section in from_docx(tmp_path / "docx" / record.storage_key).sections)


def test_msa_fields_endpoint_uses_the_engine_fee(offered, bound) -> None:
    s, proposal, run, tmp_path = offered
    http = bound[0]
    body = http.get(f"/api/v1/proposals/{proposal.id}/msa-fields").json()
    assert fee(run) in str(body["values"])


def test_thunderstaff_ignores_the_offer(offered, monkeypatch) -> None:
    import app.services.proposal_writer_service as writer
    from app.models import Campaign

    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(writer, "_proposal_campaigns", lambda p: [Campaign(name="T", variant="thunderstaff_subscription")])
    text = markdown(s, proposal, tmp_path)
    assert "| M1 | 10 | $1,600 |" in text and fee(run) not in text


def test_offer_status_reports_whether_the_offer_applies(offered, bound, monkeypatch) -> None:
    import app.services.proposal_writer_service as writer
    from app.models import Campaign

    s, proposal, run, tmp_path = offered
    http = bound[0]
    url = f"/api/v1/proposals/{proposal.id}/engine-offer"
    assert http.get(url).json()["applies"] is True
    monkeypatch.setattr(writer, "_proposal_campaigns", lambda p: [Campaign(name="T", variant="thunderstaff_subscription")])
    status = http.get(url).json()
    assert status["offer"] is not None and status["applies"] is False and status["stale_reason"] is None


def test_thunderstaff_docx_renders_subheadings_not_literal_hashes(offered, monkeypatch) -> None:
    import app.services.proposal_writer_service as writer
    from docx import Document
    from app.models import Campaign

    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(writer, "_proposal_campaigns", lambda p: [Campaign(name="T", variant="thunderstaff_subscription")])
    from app.services.variants import thunderstaff  # noqa: F401  (its pricing text uses ### subheadings)

    monkeypatch.setattr(docs, "_pricing_text", lambda proposal, draft: "Intro.\n\n### Payment Schedule\n\n| A | B |\n|---|---|\n| 1 | 2 |")
    record = docs.generate_docx(s, proposal.id, force=True, output_dir=tmp_path / "ts-docx")
    paragraphs = Document(tmp_path / "ts-docx" / record.storage_key).paragraphs
    assert not [p.text for p in paragraphs if "###" in p.text]
    assert [p.style.name for p in paragraphs if p.text == "Payment Schedule"] == ["Heading 3"]
