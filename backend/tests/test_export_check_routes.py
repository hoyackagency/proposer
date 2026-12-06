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
