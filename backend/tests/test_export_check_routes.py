# backend/tests/test_export_check_routes.py
from types import SimpleNamespace

import pytest
from sqlmodel import select

import app.services.document_service as docs_module
from app.models import AgentRun, GeneratedDocument

from tests.test_msa_2026 import TEMPLATE, add_unfillable_field, api, bound  # noqa: F401


@pytest.mark.parametrize("status", ["running", "failed", "completed"])
def test_writer_run_without_a_valid_draft_cannot_be_delivered(api, status):
    http, session, proposal = api
    session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status=status, output_json="{}"))
    session.commit()
    path = f"/api/v1/proposals/{proposal.id}/documents"
    for method, suffix in (("get", "/preview"), ("post", "/check?format=markdown"),
                           ("post", "/markdown?force=true"), ("post", "/docx"), ("post", "/pdf")):
        response = http.request(method, path + suffix)
        assert response.status_code == 409
        assert "No usable writer draft" in response.json()["detail"]
    assert session.exec(select(GeneratedDocument)).all() == []


@pytest.fixture
def setup(bound, tmp_path, monkeypatch):
    http, s, proposal, draft, _ = bound
    monkeypatch.setattr(docs_module, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(tmp_path / "out")))
    return http, s, proposal


def test_blocked_export_is_422_with_the_report(setup, tmp_path) -> None:
    http, s, proposal = setup
    add_unfillable_field(tmp_path / "MSA-2026.md")
    response = http.post(f"/api/v1/proposals/{proposal.id}/documents/docx")
    assert response.status_code == 422
    body = response.json()
    assert body["detail"] == "export blocked"
    assert "msa_missing" in {f["id"] for f in body["check_report"]["findings"]}
    assert s.exec(select(GeneratedDocument)).all() == []


def test_missing_client_details_warn_and_never_block(setup) -> None:
    http, s, proposal = setup
    response = http.post(f"/api/v1/proposals/{proposal.id}/documents/docx")
    assert response.status_code == 200
    findings = response.json()["check_report"]["findings"]
    assert [f["severity"] for f in findings if f["id"] == "msa_placeholder"] == ["warn"]
    assert "msa_missing" not in {f["id"] for f in findings}


def test_a_successful_export_answers_with_its_warnings(setup, bound, monkeypatch) -> None:
    """The web reads check_report.findings, the same items a blocked export lists (walk 2026-12-23, B4)."""
    http, s, proposal = setup
    draft = bound[3].model_copy(update={"issues_you_face": "The new setup is designed for 99.9% uptime.\n\n"
                                                           "The move has zero impact on your patient schedule."})
    monkeypatch.setattr(docs_module, "latest_proposal_draft", lambda _session, _proposal_id: draft)
    response = http.post(f"/api/v1/proposals/{proposal.id}/documents/markdown")
    assert response.status_code == 200 and response.json()["filename"]
    report = response.json()["check_report"]
    assert report["forced"] is False
    warnings = [f for f in report["findings"] if f["id"] == "warranty_language" and f["section"] == "Issues You Face"]
    assert [f["message"] for f in warnings] == [
        "This promises an uptime figure. Keep it only if your scope or your rules say so.",
        "This promises no impact or no downtime. Keep it only if your scope or your rules say so."]
    assert all(set(f) == {"id", "severity", "section", "message", "excerpt"} and f["severity"] == "warn" for f in warnings)
    assert "99.9% uptime" in warnings[0]["excerpt"] and "zero impact" in warnings[1]["excerpt"]
    listed = http.get(f"/api/v1/proposals/{proposal.id}/documents").json()
    assert [row["check_report"] for row in listed] == [report]  # the saved export keeps them


def test_force_exports_and_returns_the_report(setup, tmp_path) -> None:
    http, s, proposal = setup
    add_unfillable_field(tmp_path / "MSA-2026.md")
    body = http.post(f"/api/v1/proposals/{proposal.id}/documents/markdown?force=true").json()
    assert body["format"] == "md" and body["check_report"]["forced"] is True


def test_dry_run_returns_report_and_saves_nothing(setup, tmp_path) -> None:
    http, s, proposal = setup
    add_unfillable_field(tmp_path / "MSA-2026.md")
    response = http.post(f"/api/v1/proposals/{proposal.id}/documents/check?format=markdown")
    assert response.status_code == 200
    assert "msa_missing" in {f["id"] for f in response.json()["findings"]}
    assert s.exec(select(GeneratedDocument)).all() == []


def test_dry_run_rejects_unknown_format_and_missing_proposal(setup) -> None:
    http, s, proposal = setup
    assert http.post(f"/api/v1/proposals/{proposal.id}/documents/check?format=rtf").status_code == 422
    assert http.post("/api/v1/proposals/00000000-0000-0000-0000-000000000000/documents/check?format=pdf").status_code == 404


EXPECTED_CHECKS = {
    "placeholder": "block", "msa_missing": "block", "msa_placeholder": "warn", "upwork_leak": "block",
    "raw_markdown": "block", "total_mismatch": "block", "quote_total_mismatch": "block", "payment_conflict": "block",
    "warranty_language": "warn", "stray_dollars": "warn", "internal_leak": "block", "layout_overflow": "warn",
    "engine_stale": "block", "delivery_block_too_large": "block", "budget_unstated": "warn",
    "hidden_price_stated": "block", "hidden_price_wording": "warn", "price_choice_proposal": "block",
    "typed_price_missing": "block", "typed_amount_stated": "block", "typed_hours_stated": "warn", "quantity_unsaid": "warn",
    "price_choice_default": "warn", "contract_without_price": "warn",
    "internal_wording": "warn", "engine_run_changed": "warn", "chart_missing": "warn", "proposal_expired": "warn", "visual_unapproved": "warn",
}


def test_export_check_descriptions_name_no_vendor_and_keep_ids_and_defaults(api) -> None:
    """FB-10: the descriptions a customer reads name no company; ids, defaults and the response shape are unchanged."""
    http, _, _ = api
    checks = http.get("/api/v1/company-profile/export-checks").json()
    assert {row["id"]: row["default"] for row in checks} == EXPECTED_CHECKS
    assert all(set(row) == {"id", "default", "description"} and row["description"] for row in checks)
    assert not [row["id"] for row in checks if "Hoyack" in row["description"]]
    by_id = {row["id"]: row["description"] for row in checks}
    assert "contact details" in by_id["upwork_leak"] and "Upwork-safe" in by_id["upwork_leak"]
    assert by_id["warranty_language"].startswith("Warranty or guarantee language")
    assert "uptime" in by_id["warranty_language"] and "no downtime" in by_id["warranty_language"]
    assert "Gov" not in by_id["internal_wording"] and "Q&A" not in by_id["internal_wording"]
