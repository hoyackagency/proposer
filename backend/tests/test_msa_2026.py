from pathlib import Path

import app.services.document_service as docs
import app.services.document_storage as document_storage
from app.models import Client, Proposal
from app.services.msa_template_service import DEFAULT_MSA_FILENAME, list_msa_templates



def test_msa_2026_is_the_default_template(tmp_path, monkeypatch) -> None:
    import app.services.msa_template_service as service

    monkeypatch.setattr(service, "DOCS_DIR", tmp_path)
    (tmp_path / "MSA-2026.md").write_text("# **Master Services Agreement**\n", encoding="utf-8")
    (tmp_path / "MSA-2024.md").write_text("# **Master Services Agreement**\n", encoding="utf-8")
    assert DEFAULT_MSA_FILENAME == "MSA-2026.md"
    assert Proposal(client_id=Client().id, title="t").msa_template == "MSA-2026.md"
    defaults = [t.filename for t in list_msa_templates() if t.is_default]
    assert defaults == ["MSA-2026.md"]


def test_upwork_safe_scrubs_the_msa_2026_address_completely() -> None:
    first_paragraph = (
        "This Master Services Agreement, dated as of {{effective_date}}, is by and between Hoyack LLC, a Texas limited "
        "liability company with offices located at 118 Broadway, \\#221, San Antonio, TX 78205 (“Hoyack”), and Client."
    )
    proposal = Proposal(client_id=Client().id, title="t", upwork_safe=True)
    scrubbed = docs._upwork_safe_text(first_paragraph, proposal, None)
    for fragment in ("118 Broadway", "#221", "78205", "San Antonio"):
        assert fragment not in scrubbed


import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine
from sqlalchemy.pool import StaticPool

from app.core.db import get_session
from app.main import app


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        client = Client(company_name="Lighting Maintenance Inc.", contact_name="Michael Yoder")
        s.add(client)
        s.commit()
        proposal = Proposal(client_id=client.id, title="LMI", support_annual_percent=15.0)
        s.add(proposal)
        s.commit()
        s.refresh(proposal)
        app.dependency_overrides[get_session] = lambda: s
        try:
            yield TestClient(app), s, proposal
        finally:
            app.dependency_overrides.clear()


def test_msa_fields_are_stored_and_returned(api) -> None:
    http, s, proposal = api
    fields = {"client_entity_type": "corporation", "sow_warranty_days": 30, "commitment_package": False}
    response = http.patch(f"/api/v1/proposals/{proposal.id}", json={"msa_fields": fields})
    assert response.status_code == 200 and response.json()["msa_fields"] == fields
    s.refresh(proposal)
    assert json.loads(proposal.msa_fields_json) == fields and proposal.msa_fields == fields
    assert http.get(f"/api/v1/proposals/{proposal.id}").json()["msa_fields"] == fields


TEMPLATE = """# **Master Services Agreement**

This Agreement is between Hoyack LLC and {{client_legal_name}}, a {{client_entity_type}}.

## **1.7  Application of Commitment Provisions**

{{commitment_package_applicability_clause}}

# **Exhibit A Statement of Work**

Project: {{project_name}}

## **Scope and Product**

{{sow_scope_product_and_specifications}}

## **Schedule and Responsibilities**

{{sow_schedule_milestones_and_responsibilities}}

## **Fees and Payment**

{{sow_fees_rates_and_payment_terms}}

## **Support and Maintenance**

{{sow_support_and_maintenance}}

## **Additional Project Details**

{{sow_additional_project_details}}
"""


def add_unfillable_field(path) -> None:
    """Append a placeholder no source can fill, so the MSA still reports a truly missing field (client details never block)."""
    path.write_text(path.read_text(encoding="utf-8") + "\n\n{{owner_must_supply}}\n", encoding="utf-8")


@pytest.fixture
def bound(api, tmp_path, monkeypatch):
    import app.services.document_service as docs_module
    import app.services.msa_template_service as service
    from app.schemas.proposal_writer import Exhibit, PricingCostModel, ProposalDraft

    monkeypatch.setattr(service, "DOCS_DIR", tmp_path)
    (tmp_path / "MSA-2026.md").write_text(TEMPLATE, encoding="utf-8")
    http, s, proposal = api
    proposal.msa_template = "MSA-2026.md"
    s.add(proposal)
    s.commit()
    draft = ProposalDraft(
        overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=["Hosting is excluded."],
        pricing="| Milestone | Hours | Estimate |\n| --- | ---: | ---: |\n| M1 | 10 | $1,600 |\n\nPayment terms: advance. Each production release carries a 30-day warranty.",
        executive_summary="e", adversarial_estimate_notes=[],
        pricing_model=PricingCostModel(billing_rate=160, milestones=[dict(milestone="M1", scope="Plan", hours=10, estimate=1600, tasks=[dict(task="Map", hours=10)])]),
        exhibits=[Exhibit(title="Milestone task breakdown", columns=["Milestone", "Task"], rows=[["M1", "Map"]], source="computed"),
                  Exhibit(title="Delivery range", columns=["Point", "Hours"], rows=[["P50", "8"]], source="writer")],
    )
    monkeypatch.setattr(docs_module, "latest_proposal_draft", lambda _s, _pid: draft)
    return http, s, proposal, draft, tmp_path


def test_bound_markdown_puts_schedules_in_the_sow_and_no_body_section(bound) -> None:
    import app.services.document_service as docs_module

    http, s, proposal, draft, tmp_path = bound
    client = s.get(Client, proposal.client_id)
    text = docs_module._render_markdown(proposal, client, [], None, draft, tmp_path)
    assert "# Appendices" not in text and "[Appendices]" not in text and "{{" not in text
    schedule_part = text.split("## **Schedule and Responsibilities**")[1].split("## **Fees and Payment**")[0]
    assert "### Schedule A-1 — Milestone task breakdown" in schedule_part and "Fees and Payment below" in schedule_part
    fees_part = text.split("## **Fees and Payment**")[1].split("## **Support and Maintenance**")[0]
    assert "| M1 | 10 | $1,600 |" in fees_part
    assert "### Schedule A-2 — Delivery range" in text.split("## **Additional Project Details**")[1]
    assert "This Agreement is between Hoyack LLC and Lighting Maintenance Inc., a company." in text
    assert "warranty" not in text.split("## **Support and Maintenance**")[1].split("## **Additional Project Details**")[0].lower()


def test_bound_docx_renders_the_schedules_inside_the_msa(bound) -> None:
    from docx import Document as DocxDocument
    import app.services.document_service as docs_module

    http, s, proposal, draft, tmp_path = bound
    record = docs_module.generate_docx(s, proposal.id, force=True)
    paragraphs = [p.text for p in DocxDocument(document_storage.resolve(record.storage_key)).paragraphs]
    assert "Schedule A-1 — Milestone task breakdown" in paragraphs and "Appendices" not in paragraphs
    assert not any("{{" in p for p in paragraphs)


def test_unbound_proposal_prints_appendices_in_the_body(bound) -> None:
    import app.services.document_service as docs_module

    http, s, proposal, draft, tmp_path = bound
    proposal.msa_template = "none"
    client = s.get(Client, proposal.client_id)
    text = docs_module._render_markdown(proposal, client, [], None, draft, tmp_path)
    assert "# Appendices" in text and "## Appendix A — Milestone task breakdown" in text and "- [Appendices](#appendices)" in text


def test_msa_fields_route_reports_values_and_missing(bound) -> None:
    http, s, proposal, draft, tmp_path = bound
    body = http.get(f"/api/v1/proposals/{proposal.id}/msa-fields").json()
    assert body["template"] == "MSA-2026.md" and body["binds_schedules"] is True
    assert body["values"]["client_legal_name"] == "Lighting Maintenance Inc."
    assert body["missing"] == []
    assert body["placeholders"] == ["client_entity_type"]  # the stand-in template only uses this client field
    assert body["values"]["client_entity_type"] == "company"


@pytest.mark.parametrize("fields", [{"commitment_package": "false"}, {"effective_date": {"a": 1}}, {"x": [1]}])
def test_invalid_msa_fields_are_rejected(api, fields) -> None:
    http, s, proposal = api
    assert http.patch(f"/api/v1/proposals/{proposal.id}", json={"msa_fields": fields}).status_code == 422


def test_print_html_keeps_hard_line_breaks() -> None:
    import app.services.document_service as docs_module

    html_text = docs_module._parse_markdown("# Title\n\nClient: LMI  \nProject: X\n", Path("/tmp"))
    assert "Client: LMI<br>" in html_text.replace("<br> ", "<br>") and "Project: X" in html_text


def test_gov_and_preview_fill_placeholders(tmp_path, monkeypatch) -> None:
    import app.services.document_service as docs_module

    filled = docs_module._fill_msa_template("Between Hoyack and {{client_legal_name}} under {{governing_law_state}} law.", None, Client(company_name="LMI"), None)
    assert filled == "Between Hoyack and LMI under Texas law."


def test_missing_template_does_not_hide_appendices(api) -> None:
    import app.services.document_service as docs_module

    http, s, proposal = api
    proposal.msa_template = "Does-Not-Exist.md"
    assert docs_module._schedules_bound(proposal) is False


def test_paragraph_ending_in_double_space_has_no_trailing_break() -> None:
    import app.services.document_service as docs_module

    assert "<p>Prepared for:</p>" in docs_module._parse_markdown("# Title\n\n# Pricing\n\nPrepared for:  \n\nNext\n", Path("/tmp"))


def test_support_annual_percent_round_trip_and_bounds(api) -> None:
    http, s, proposal = api
    assert http.patch(f"/api/v1/proposals/{proposal.id}", json={"support_annual_percent": 15}).json()["support_annual_percent"] == 15
    assert http.patch(f"/api/v1/proposals/{proposal.id}", json={"support_annual_percent": 101}).status_code == 422
    assert http.patch(f"/api/v1/proposals/{proposal.id}", json={"support_annual_percent": None}).json()["support_annual_percent"] is None


def test_upwork_safe_signature_block_closes_before_the_msa() -> None:
    import app.services.document_service as docs_module

    markdown = "# Executive Summary\n\nThanks.\n\n-Brandon Cross\nCEO, Hoyack LLC\n\n##########\n\n---\n\n# **Master Services Agreement**\n\n## **Client**\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n"
    html_text = docs_module._parse_markdown(markdown, Path("/tmp"))
    assert "<p>## " not in html_text and "<p>| A" not in html_text and "<p>---</p>" not in html_text
    # The MSA is an attachment: its heading is present and never numbered.
    assert "<h1>Master Services Agreement</h1>" in html_text and "<h2>Client</h2>" in html_text and "<table" in html_text
    assert '<span class="num">' not in html_text[html_text.index("Master Services Agreement"):]


def test_payment_terms_setting_round_trip_and_validation(api) -> None:
    http, s, proposal = api
    terms = {"type": "upwork_escrow", "advance_percent": 20, "review_days": 5}
    body = http.patch(f"/api/v1/proposals/{proposal.id}", json={"payment_terms": terms}).json()
    assert body["payment_terms"]["type"] == "upwork_escrow" and body["payment_terms"]["review_days"] == 5
    assert http.patch(f"/api/v1/proposals/{proposal.id}", json={"payment_terms": {"type": "net", "advance_percent": 120}}).status_code == 422
    assert http.patch(f"/api/v1/proposals/{proposal.id}", json={"payment_terms": None}).json()["payment_terms"] is None


def _deposit_draft():
    from app.schemas.payment_terms import PaymentTerms
    from tests.quote_fixtures import draft_with, pricing_model

    return draft_with(pricing_model(payment_terms=PaymentTerms(type="deposit_monthly", advance_percent=20)), pricing="p")


def test_msa_fields_preview_matches_export_due_at_signing(bound, monkeypatch) -> None:
    import app.services.document_service as docs_module
    from app.services import engagement_binding, msa_fields
    from app.services.engine_pricing import bind_standard
    from tests.quote_fixtures import quote_line

    http, s, proposal, _draft, _tmp = bound
    draft = _deposit_draft()
    monkeypatch.setattr(docs_module, "latest_proposal_draft", lambda _s, _pid: draft)
    s.add(quote_line(0, "Firewall appliance", "physical_good", "one_time", "3", "499.99", proposal_id=proposal.id))
    s.commit()
    s.refresh(proposal)
    exported = engagement_binding.bind(s, proposal, bind_standard(s, proposal, draft, charts=True), charts=True)
    expected = msa_fields._sow_values(proposal, exported, {})["sow_fees_rates_and_payment_terms"]
    assert "| Due at signing |" in expected and "the project deposit" in expected
    values = http.get(f"/api/v1/proposals/{proposal.id}/msa-fields").json()["values"]
    fees = values["sow_fees_rates_and_payment_terms"]
    for needle in [line for line in expected.splitlines() if line.startswith("| Due at signing") or line.startswith("Due at signing covers")]:
        assert needle in fees


def test_msa_fields_preview_without_lines_does_not_bind_the_schedule(bound, monkeypatch) -> None:
    import app.services.document_service as docs_module
    from app.services import engagement_binding

    http, s, proposal, _draft, _tmp = bound
    monkeypatch.setattr(docs_module, "latest_proposal_draft", lambda _s, _pid: _deposit_draft())

    def boom(*args, **kwargs):
        raise AssertionError("engagement_binding.bind must not run without quote lines")

    monkeypatch.setattr(engagement_binding, "bind", boom)
    body = http.get(f"/api/v1/proposals/{proposal.id}/msa-fields").json()
    assert body["values"]["sow_fees_rates_and_payment_terms"] == "p"


def test_sow_uses_current_providers_proposal(bound):
    from app.services.identity import ExportIdentity, identity_scope
    from app.services.msa_fields import msa_values_and_gaps
    from tests.identity_fixtures import other_identity
    from tests.settings_fixtures import CLIENT_ORG

    _, _, proposal, draft, _ = bound
    assert "Hoyack's proposal" in msa_values_and_gaps(proposal, None, draft)[0]["sow_scope_product_and_specifications"]
    proposal.organization_id = CLIENT_ORG
    provider = other_identity()
    with identity_scope(ExportIdentity(provider, CLIENT_ORG)):
        values, _ = msa_values_and_gaps(proposal, None, draft)
    scope = values["sow_scope_product_and_specifications"]
    assert f"{provider.legal_name}'s proposal" in scope and "Hoyack" not in scope
