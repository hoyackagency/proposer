"""Gov acceptance coverage using Acme's explicitly fictional RFP."""
import json
import logging
from pathlib import Path
from uuid import UUID

import pytest
from docx import Document
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlmodel import Session, SQLModel, create_engine, select
from sqlalchemy.pool import StaticPool

from app.models import AgentRun, Client, Proposal, PricingModel, QARecord, Campaign
from app.schemas.gov import (
    BidContext, GovDraftUpdate, GovNarrative, GovOutline, GovSection, GovTable, OutlineDeliverable, OutlineMilestone, OutlineRole,
    OutlineWorkPackage,
)
from app.schemas.proposal_writer import ProposalWriterRequest, ProposalSectionRegenerateRequest, PricingCostModel
from app.services import gov_writer_service as gov, proposal_writer_service as pws, document_service as docs
from app.services import document_storage
from app.services.variants.registry import RetiredVariantError
from app.services.document_profiles import GOV_SECTIONS, GOV_BY_ID, parse_draft

RFP = Path(__file__).parent / "fixtures" / "acme-rfp.md"


def acme_context():
    return BidContext.model_validate({
        "buyer_type": "private", "buyer_name": "Acme Manufacturing (synthetic)", "reference": "ACME-2026-017",
        "due_date": "2026-11-20 17:00 America/Chicago", "period_of_performance": "Eight weeks after kickoff",
        "instructions": RFP.read_text(), "evaluation_factors": "Technical fit, delivery risk, relevant experience, total price; no numeric weights supplied",
        "required_volumes": "Separate technical and pricing volumes", "formatting": "Technical volume: 10 pages, 11-point Arial",
        "required_forms": "Signed supplier declaration", "offeror": "Example Delivery LLC (fictional)",
        "capabilities": "Fictional example company with document-review delivery experience.",
        "staffing": "Proposed delivery lead and automation engineer; names uncommitted",
        "assumptions": "Acme provides mailbox access, test data and acceptance decisions.",
        "requirements": [{"id": f"ACME-R{i}", "text": text, "source": f"RFP 3.{i}"} for i, text in enumerate([
            "Read PDF attachments from one Microsoft 365 shared mailbox", "Extract PO fields into review spreadsheet with buyer target 95% accuracy on 25 supplied documents",
            "Require human approval; no production ERP posting", "Export receipt, change and approval audit trail", "Deliver handover guide and one training session"], 1)],
        "past_performance": [{"project": "Example Parts Co pilot (fictional)", "performer_role": "Example Delivery LLC, prime contractor (fictional)", "dates": "2025", "scope": "Inbox intake and human approval queue", "result": "Pilot accepted; no measured benefit supplied", "relevance": "Similar document review workflow", "reference": ""}],
    })


def acme_narrative(*args, **kwargs):
    sections = []
    for definition in GOV_SECTIONS:
        content = {
            "executive_summary": "Acme seeks a controlled purchase-order intake pilot. We propose a mailbox intake queue, review spreadsheet, human approval and auditable handover.",
            "requirements_understanding": "The pilot supports two coordinators and excludes production ERP posting. The 95% accuracy threshold on the agreed 25-document set is a buyer acceptance target.",
            "technical_approach": "Proposed approach: read the authorized shared mailbox, extract PO fields into a review queue, require human approval, and export the audit trail. Verify each requirement against Acme's supplied samples.",
            "management_staffing": "Proposed delivery lead and automation engineer. Weekly progress review, with access blockers escalated to the operations lead. [Input needed: committed personnel]",
            "schedule_deliverables": "Proposed delivery in eight weeks after access is available. Operations lead reviews and accepts the pilot and handover.",
            "quality_risk": "Validate representative documents before expansion. Keep human approval and review exceptions before marking items ready.",
            "assumptions_exceptions": "Acme supplies mailbox access, representative test data and acceptance decisions. Production ERP posting is excluded.",
        }.get(definition.id, "")
        table = GovTable(columns=list(definition.columns)) if definition.columns else None
        if definition.id == "requirements_matrix":
            table.rows = [dict(zip(definition.columns, [r.id, r.source, r.text, r.evaluation_factor, "technical_approach", f"Demonstration and acceptance record for {r.id}", "addressed"])) for r in acme_context().requirements]
        elif definition.id == "schedule_deliverables":
            table.rows = [dict(zip(definition.columns, ["D1", "Intake and review pilot", "ACME-R1, ACME-R2, ACME-R3, ACME-R4", "Week 6, proposed", "Automation engineer", "Buyer-supplied 25-document test; 95% field accuracy target", "Acme operations lead"])), dict(zip(definition.columns, ["D2", "Handover and training", "ACME-R5", "Week 8, proposed", "Delivery lead", "Guide delivered and training completed", "Acme operations lead"]))]
        elif definition.id == "quality_risk":
            table.rows = [dict(zip(definition.columns, ["Mailbox access delayed", "ACME-R1", "Unassessed", "Confirm access before kickoff", "Delivery lead"]))]
        sections.append(GovSection(id=definition.id, content=content, table=table, sources=["RFP 3.1–3.5"]))
    if kwargs.get("section_id"):
        sections = [s for s in sections if s.id == kwargs["section_id"]]
    return GovNarrative(sections=sections, assumptions=["Buyer supplies access and test data"])


def acme_outline():
    """The shared plan for Acme's RFP: the deliverables, milestones and roles of acme_narrative's schedule table."""
    return GovOutline(
        deliverables=[
            OutlineDeliverable(id="D1", name="Intake and review pilot", requirement_ids=["ACME-R1", "ACME-R2", "ACME-R3", "ACME-R4"], milestone="M1"),
            OutlineDeliverable(id="D2", name="Handover and training", requirement_ids=["ACME-R5"], milestone="M2"),
        ],
        work_packages=[
            OutlineWorkPackage(name="Intake and review", summary="Read the shared mailbox, extract PO fields into a review queue, require human approval and export the audit trail.", requirement_ids=["ACME-R1", "ACME-R2", "ACME-R3", "ACME-R4"]),
            OutlineWorkPackage(name="Handover", summary="Handover guide and one training session.", requirement_ids=["ACME-R5"]),
        ],
        roles=[OutlineRole(role="Delivery lead", responsibility="Schedule, weekly reporting and handover"),
               OutlineRole(role="Automation engineer", responsibility="Intake, extraction and the review queue")],
        milestones=[OutlineMilestone(id="M1", name="Pilot accepted", timing="Week 6, proposed"),
                    OutlineMilestone(id="M2", name="Handover complete", timing="Week 8, proposed")],
        key_assumptions=["Acme provides mailbox access, test data and acceptance decisions."],
    )


@pytest.fixture
def session(monkeypatch, tmp_path):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {"hermes_profile": "test-profile"})
    monkeypatch.setattr(pws, "_proposal_campaigns", lambda _: [])
    monkeypatch.setattr(gov, "_generate_narrative", acme_narrative)
    monkeypatch.setattr(docs.get_settings(), "generated_documents_dir", str(tmp_path / "exports"))
    with Session(engine) as db:
        yield db


def seed(session, context=True):
    client = Client(company_name="Acme Manufacturing (synthetic)", contact_name="Alex Example", billing_rate=150)
    session.add(client); session.commit()
    proposal = Proposal(client_id=client.id, title="Synthetic Acme RFP Response", proposal_template="gov", msa_template="none", bid_context_json=acme_context().model_dump_json() if context else "{}")
    session.add(proposal); session.commit()
    session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="meeting_notes", question="Synthetic RFP", answer=RFP.read_text()))
    session.add(PricingModel(proposal_id=proposal.id, model_type="t_and_m", hourly_rate=150, estimated_hours=120, total_project_budget=18000))
    session.commit()
    return proposal


def generate(session, proposal):
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest())
    return run, parse_draft(json.loads(run.output_json))


def test_acme_requirements_evidence_and_pricing(session):
    proposal = seed(session)
    run, draft = generate(session, proposal)
    assert draft.template_key == "gov" and draft.template_version == 1
    assert [s.id for s in draft.sections] == [s.id for s in GOV_SECTIONS]
    matrix = next(s for s in draft.sections if s.id == "requirements_matrix")
    assert {r["Requirement ID"] for r in matrix.table.rows} == {f"ACME-R{i}" for i in range(1, 6)}
    assert all(r["Source"].startswith("RFP 3.") for r in matrix.table.rows)
    price = next(s for s in draft.sections if s.id == "price_cost")
    assert "$18,000.00" in price.content and "deposit" not in price.content.lower()
    assert not draft.attach_msa
    assert run.status == "needs_review"
    assert {"check:required_volumes", "check:required_forms", "check:formatting"} <= {r.id for r in draft.review_items}
    assert "fictional" in next(s for s in draft.sections if s.id == "qualifications_past_performance").table.rows[0]["Project / customer"]


def test_generic_private_bid_requires_no_federal_fields(session):
    proposal = seed(session, context=False)
    _, draft = generate(session, proposal)
    text = docs.render_preview_html(session, proposal.id)
    assert "Input needed: verified capabilities" in text
    assert all(term not in text for term in ["CAGE:", "UEI:", "Master Services Agreement", "Issues You Face"])
    assert not next(s for s in draft.sections if s.id == "administrative").applicable


def test_edit_regenerate_and_template_switch_preserve_history(session, monkeypatch):
    proposal = seed(session)
    original, draft = generate(session, proposal)
    summary = draft.sections[0]
    summary.content = "Operator edited executive summary."
    edited = pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=draft.sections))
    proposal.proposal_template = "default"; session.add(proposal); session.commit()
    def regen(*args, **_):
        return GovNarrative(sections=[GovSection(id="technical_approach", content="Revised technical response with human approval and audit evidence.")])
    monkeypatch.setattr(gov, "_generate_narrative", regen)
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="technical_approach"))
    result = parse_draft(json.loads(regenerated.output_json))
    assert result.sections[0].content == summary.content
    assert result.pricing_snapshot == draft.pricing_snapshot
    assert session.get(AgentRun, original.id).output_json == original.output_json
    assert len(session.exec(select(AgentRun)).all()) == 3
    assert "Technical Approach" in docs.render_preview_html(session, proposal.id)


OLD_MODEL_KEYS = {"llm_provider", "llm_model", "reasoning_effort", "thinking_mode", "thinking_budget_tokens"}


def _stored_as_pre_ws8(session, run):
    """Rewrite a Gov run's record the way a draft written through a direct provider before WS8 stored it."""
    stored = json.loads(run.input_json)
    stored.pop("hermes_profile", None)
    stored.update(llm_provider="openai", llm_model="gpt-5.6-sol", reasoning_effort="medium", thinking_mode=None, thinking_budget_tokens=None)
    run.input_json = json.dumps(stored)
    run.model_used = "openai/gpt-5.6-sol"
    session.add(run); session.commit()


def test_a_gov_run_records_the_profile_in_place_of_the_old_model_keys(session):
    proposal = seed(session)
    run, _ = generate(session, proposal)
    stored = json.loads(run.input_json)
    assert "hermes_profile" in stored and not OLD_MODEL_KEYS & stored.keys()
    # The request named no profile; the record names the one that wrote the draft, as the standard path does.
    assert run.status == "needs_review" and stored["hermes_profile"] == "test-profile"


def test_a_section_of_a_draft_written_through_a_direct_provider_regenerates_through_the_default_profile(session, monkeypatch):
    """WS8: a Gov run stored before the cut-over names llm_provider "openai"; regenerating a section must not trip the
    new request validation, and the section is rewritten through the configured default profile, never the old model.
    The new run records that profile and its label, not the old model keys or the parent's label."""
    proposal = seed(session)
    run, _ = generate(session, proposal)
    _stored_as_pre_ws8(session, run)
    requests = []

    def regen(*args, **_):
        requests.append(args[2])
        return GovNarrative(sections=[GovSection(id="technical_approach", content="Revised technical response.")])

    monkeypatch.setattr(gov, "_generate_narrative", regen)
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="technical_approach"))
    assert requests[0].hermes_profile is None and requests[0].llm_provider is None
    record = json.loads(regenerated.input_json)
    assert not OLD_MODEL_KEYS & record.keys() and record["hermes_profile"] is None
    assert regenerated.model_used == "hermes/gov-writer"  # Gov sections are the gov role's step (WS18)
    assert next(s for s in parse_draft(json.loads(regenerated.output_json)).sections if s.id == "technical_approach").content == "Revised technical response."


def test_an_edit_of_a_draft_written_through_a_direct_provider_records_the_profile_not_the_old_model_keys(session):
    """The edit keeps the writer request with the profile in place of the old model keys, and keeps the parent's label:
    an edit sends nothing to a model."""
    proposal = seed(session)
    run, draft = generate(session, proposal)
    _stored_as_pre_ws8(session, run)
    draft.sections[0].content = "Operator edited executive summary."
    edited = pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=draft.sections))
    record = json.loads(edited.input_json)
    assert not OLD_MODEL_KEYS & record.keys() and record["hermes_profile"] is None
    assert record["edited_from_run_id"] == str(run.id) and edited.model_used == "openai/gpt-5.6-sol"


def test_cannot_edit_price_or_clear_objective_gaps(session):
    proposal = seed(session)
    _, draft = generate(session, proposal)
    next(s for s in draft.sections if s.id == "price_cost").content = "$1"
    with pytest.raises(ValueError, match="Pricing is computed"):
        pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=draft.sections))
    draft = pws.latest_proposal_draft(session, proposal.id)
    for item in draft.review_items:
        item.resolved = True; item.resolution = "Reviewed"
    run = pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", review_items=draft.review_items))
    assert any(not r.resolved and r.id == "check:missing:management_staffing" for r in parse_draft(json.loads(run.output_json)).review_items)


def test_omission_rechecks_coverage_and_ignores_legacy_hide_scope(session):
    proposal = seed(session); proposal.hide_scope_limitations = True; session.add(proposal); session.commit()
    _, draft = generate(session, proposal)
    technical = next(s for s in draft.sections if s.id == "technical_approach")
    technical.applicable = False; technical.omission_reason = "Operator omission for test"
    pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=draft.sections))
    result = pws.latest_proposal_draft(session, proposal.id)
    assert len([r for r in result.review_items if r.kind == "coverage"]) == 5
    text = docs.render_preview_html(session, proposal.id)
    assert "Assumptions, Dependencies, and Exceptions" in text
    assert "4. Technical Approach" not in text


def test_saved_unknown_version_and_failed_run_do_not_export(session, monkeypatch):
    proposal = seed(session)
    run, draft = generate(session, proposal)
    raw = draft.model_dump(); raw["template_version"] = 999
    run.output_json = json.dumps(raw); session.add(run); session.commit()
    with pytest.raises(ValueError, match="Unsupported"):
        docs.generate_markdown(session, proposal.id)
    monkeypatch.setattr(gov, "_generate_narrative", lambda *a, **_: (_ for _ in ()).throw(RuntimeError("writer unavailable")))
    with pytest.raises(RuntimeError, match="unavailable"):
        generate(session, proposal)
    with pytest.raises(ValueError, match="No completed"):
        docs.generate_docx(session, proposal.id)


def unauthorized(*args, **kwargs):
    raise RuntimeError("Error code: 401 - Bearer sk-live-secret rejected")


def test_a_failed_gov_run_stores_its_error_without_credentials(session, monkeypatch):
    proposal = seed(session)
    monkeypatch.setattr(gov, "_generate_narrative", unauthorized)
    with pytest.raises(RuntimeError, match="401"):  # the caller still gets the original exception
        pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(force_llm=True))
    run = session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).one()
    assert run.status == "failed"
    assert "[REDACTED]" in run.error_message and "sk-live-secret" not in run.error_message
    assert json.loads(run.input_json)["hermes_profile"] is None  # a failed run keeps the request's value


def test_a_failed_section_regeneration_returns_its_error_without_credentials(session, monkeypatch):
    from app.main import app
    from app.api.deps import get_session
    app.dependency_overrides[get_session] = lambda: session
    try:
        proposal = seed(session)
        generate(session, proposal)
        monkeypatch.setattr(gov, "_generate_narrative", unauthorized)
        response = TestClient(app).post(f"/api/v1/proposals/{proposal.id}/agents/draft/regenerate-section", json={"section_key": "technical_approach"})
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail.startswith("Section regeneration failed:") and "[REDACTED]" in detail and "sk-live-secret" not in detail


def schema_mismatch(*args, **kwargs):
    from pydantic import BaseModel

    class Draft(BaseModel):
        x: int

    Draft(x="Bearer sk-live-secret")  # the ValidationError echoes the input value


def value_error(*args, **kwargs):
    raise ValueError("Error code: 401 - Bearer sk-live-secret rejected")


def post_failed_write_from_input(session, monkeypatch, caplog, writer):
    """POST write-from-input with the writer patched to fail; returns the response and what the route's logger emitted."""
    import app.api.routes.agents as routes
    from app.main import app
    from app.api.deps import get_session
    caplog.set_level(logging.WARNING, logger=routes.LOGGER.name)
    monkeypatch.setattr(routes, "run_proposal_writer", writer)
    app.dependency_overrides[get_session] = lambda: session
    try:
        proposal = seed(session)
        response = TestClient(app).post(f"/api/v1/proposals/{proposal.id}/agents/write-from-input", json={"input_text": "Notes.", "force_llm": True})
    finally:
        app.dependency_overrides.clear()
    # Formatted as a handler would, so an attached traceback (exc_info) counts as logged text too.
    return response, "\n".join(caplog.handler.format(r) for r in caplog.records if r.name == routes.LOGGER.name)


def test_a_failed_write_from_input_returns_and_logs_its_error_without_credentials(session, monkeypatch, caplog):
    response, logged = post_failed_write_from_input(session, monkeypatch, caplog, unauthorized)
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail.startswith("Proposal writer failed:") and "[REDACTED]" in detail and "sk-live-secret" not in detail
    assert "write_from_input.failed" in logged  # the route logged the failure, so the next line is not vacuous
    assert "sk-live-secret" not in logged


def no_json(*args, **kwargs):
    raise pws.WriterOutputError("Error code: 401 - Bearer sk-live-secret rejected")


@pytest.mark.parametrize("writer, event", [
    (schema_mismatch, "write_from_input.schema_mismatch"),
    (value_error, "write_from_input.value_error"),
    (no_json, "write_from_input.writer_output_error"),
])
def test_write_from_input_warnings_are_logged_without_credentials(session, monkeypatch, caplog, writer, event):
    _, logged = post_failed_write_from_input(session, monkeypatch, caplog, writer)
    assert event in logged
    assert "sk-live-secret" not in logged


def test_a_writer_answer_without_json_raises_writer_output_error():
    with pytest.raises(pws.WriterOutputError, match=r"^The proposal writer did not return JSON\.$"):
        pws._extract_json("Sure, here is the proposal you asked for.")
    assert issubclass(pws.WriterOutputError, ValueError)


@pytest.mark.parametrize("route, writer, body", [
    ("write-from-input", "run_proposal_writer", {"input_text": "Notes.", "force_llm": True}),
    ("write-proposal", "run_proposal_writer", {"force_llm": True}),
    ("draft/regenerate-section", "regenerate_proposal_section", {"section_key": "technical_approach"}),
])
def test_a_writer_answer_without_json_is_a_502_not_a_404(session, monkeypatch, route, writer, body):
    import app.api.routes.agents as routes
    from app.main import app
    from app.api.deps import get_session

    def answered_without_json(*args, **kwargs):
        raise pws.WriterOutputError("the model did not return JSON")

    monkeypatch.setattr(routes, writer, answered_without_json)
    app.dependency_overrides[get_session] = lambda: session
    try:
        proposal = seed(session)
        response = TestClient(app).post(f"/api/v1/proposals/{proposal.id}/agents/{route}", json=body)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 502
    assert response.json()["detail"] == "Proposal writer failed: the model did not return JSON"


def test_no_draft_no_gov_placeholder_export(session):
    proposal = seed(session)
    for fn in (docs.generate_markdown, docs.generate_docx, docs.generate_pdf, docs.render_preview_html):
        with pytest.raises(ValueError, match="valid Gov draft"):
            fn(session, proposal.id)


def test_markdown_docx_and_html_share_sections_prices_and_no_internal_notes(session):
    proposal = seed(session)
    _, draft = generate(session, proposal)
    md = docs.generate_markdown(session, proposal.id, force=True)
    word = docs.generate_docx(session, proposal.id, force=True)
    html = docs.render_preview_html(session, proposal.id)
    markdown = document_storage.resolve(md.storage_key).read_text()
    doc = Document(document_storage.resolve(word.storage_key))
    text = "\n".join(p.text for p in doc.paragraphs)
    for section in draft.sections:
        if section.applicable:
            assert section.title in markdown and section.title in html and section.title in text
    for output in [markdown, html, text]:
        assert "$18,000.00" in output and "DRAFT" in output
        assert "check:required_volumes" not in output and "Issues You Face" not in output
    assert doc.tables and doc.tables[0].rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    second = docs.generate_markdown(session, proposal.id, force=True)
    assert second.storage_key != md.storage_key and document_storage.resolve(md.storage_key).exists()


def test_gov_docx_renders_attached_msa_headings_as_word_headings(session, monkeypatch, tmp_path):
    from app.services import msa_template_service
    msa = tmp_path / "msa.md"
    msa.write_text("# **Master Services Agreement**\n\n## **1  Definitions**\n\n### 1.1 Terms\n\nBetween Hoyack and {{client_legal_name}}.")
    monkeypatch.setattr(msa_template_service, "resolve_msa_path", lambda _filename, _organization=None: msa)
    proposal = seed(session); proposal.gov_attach_msa = True; proposal.msa_template = "msa.md"
    session.add(proposal); session.commit()
    generate(session, proposal)
    record = docs.generate_docx(session, proposal.id, force=True)
    styles = {p.text: p.style.name for p in Document(document_storage.resolve(record.storage_key)).paragraphs}
    assert styles["Master Services Agreement"] == "Heading 1"
    assert styles["1  Definitions"] == "Heading 2"
    assert styles["1.1 Terms"] == "Heading 3"
    assert not [t for t in styles if t.lstrip().startswith("#")]
    assert "raw_markdown" not in {f["id"] for f in json.loads(record.check_report_json)["findings"]}


def test_pdf_toc_tracks_headings_not_matrix_cross_references(session):
    import shutil
    from pypdf import PdfReader
    from app.services.gov_document_service import _pdf_toc_pages, _export_parts
    if not any(shutil.which(cmd) for cmd in ["chromium", "google-chrome", "chromium-browser"]):
        pytest.skip("PDF export requires Chromium")
    proposal = seed(session)
    _, draft = generate(session, proposal)
    # Force the approach onto a later page than its repeated matrix references.
    matrix = next(s for s in draft.sections if s.id == "requirements_matrix")
    matrix.content = "\n\n".join(["Requirement response locations are cross-references, not section headings. " * 5] * 15)
    pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=draft.sections))
    pdf = docs.generate_pdf(session, proposal.id, force=True)
    reader = PdfReader(document_storage.resolve(pdf.storage_key))
    pages = _pdf_toc_pages(document_storage.resolve(pdf.storage_key), _export_parts(draft))
    assert pages["technical_approach"] > pages["requirements_matrix"]
    assert list(pages.values()) == sorted(pages.values())
    assert len(pages) == len([s for s in draft.sections if s.applicable])
    assert "DRAFT" in reader.pages[0].extract_text()


def test_api_settings_and_draft_contract(session):
    from app.main import app
    from app.api.deps import get_session
    app.dependency_overrides[get_session] = lambda: session
    try:
        proposal = seed(session)
        client = TestClient(app)
        path = f"/api/v1/proposals/{proposal.id}"
        assert client.patch(path, json={"proposal_template": "invalid"}).status_code == 422
        assert client.patch(path, json={"proposal_template": None}).status_code == 422
        response = client.patch(path, json={"bid_context": acme_context().model_dump()})
        assert response.status_code == 200 and response.json()["bid_context"]["reference"] == "ACME-2026-017"
        assert client.get(path).json()["proposal_template"] == "gov"
        generate(session, proposal)
        response = client.patch(path + "/agents/draft", json={"template_key": "gov", "review_items": []})
        assert response.status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_registry_and_input_validation():
    with pytest.raises(ValidationError):
        BidContext(requirements=[{"id": "R1", "text": "a"}, {"id": "R1", "text": "b"}])
    with pytest.raises(ValidationError):
        GovSection(id="technical_approach", applicable=False)
    with pytest.raises(ValueError):
        gov.normalize_sections([GovSection(id="invented")])


def test_visible_heading_references_are_canonicalized_and_rendered_readably(session):
    proposal = seed(session)
    _, draft = generate(session, proposal)
    matrix = next(s for s in draft.sections if s.id == "requirements_matrix")
    matrix.table.rows[0]["Response section"] = "Technical Approach; Schedule, Deliverables, and Acceptance"
    updated = gov.refresh_review(draft, proposal)
    assert matrix.table.rows[0]["Response section"] == "technical_approach; schedule_deliverables"
    assert matrix.table.rows[0]["Coverage"] == "addressed"
    from app.services.gov_document_service import markdown
    text = markdown(updated, proposal, session.get(Client, proposal.client_id))
    assert "4. Technical Approach; 6. Schedule, Deliverables, and Acceptance" in text


def test_generation_and_regeneration_keep_unrelated_model_review_items(session, monkeypatch):
    from app.schemas.gov import ReviewItem
    proposal = seed(session)
    def first(*args, **_):
        result = acme_narrative()
        result.review_items = [ReviewItem(id="r1", kind="evidence", section_id="management_staffing", explanation="Confirm staff")]
        return result
    monkeypatch.setattr(gov, "_generate_narrative", first)
    generate(session, proposal)
    def second(*args, **_):
        return GovNarrative(sections=[GovSection(id="executive_summary", content="Revised summary")], review_items=[ReviewItem(id="r1", kind="evidence", section_id="executive_summary", explanation="Confirm summary")])
    monkeypatch.setattr(gov, "_generate_narrative", second)
    run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="executive_summary"))
    messages = {r.explanation for r in parse_draft(json.loads(run.output_json)).review_items}
    assert {"Confirm staff", "Confirm summary"} <= messages


def test_masking_and_unsafe_source_text_are_not_rendered_as_html(session):
    proposal = seed(session)
    proposal.upwork_safe = True; session.add(proposal); session.commit()
    _, draft = generate(session, proposal)
    draft.sections[0].content = '<script>alert("x")</script> Contact bidder@example.com'
    pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=draft.sections))
    rendered = docs.render_preview_html(session, proposal.id)
    assert "<script>" not in rendered and "&lt;script&gt;" in rendered
    assert "bidder@example.com" not in rendered
    assert "##########" not in rendered
    assert any(r.id == "check:contact_masking" for r in draft.review_items)


def test_supplied_clin_labels_preserve_amounts(session):
    proposal = seed(session)
    context = acme_context().model_dump()
    context["price_items"] = [{"item_id": "CLIN 0001", "description": "Acme pilot", "period": "Base period"}]
    proposal.bid_context_json = json.dumps(context); session.add(proposal); session.commit()
    _, draft = generate(session, proposal)
    row = next(s for s in draft.sections if s.id == "price_cost").table.rows[0]
    assert row["Item"] == "CLIN 0001" and row["Amount"] == "$18,000.00" and row["Quantity / unit"] == "120 hours"


def test_planning_keeps_calculator_totals_and_a_retired_campaign_is_refused(session):
    from app.schemas.planning import PlanningScopeInputs
    from app.services.pricing.planning import price_planning_scope
    proposal = seed(session)
    client = session.get(Client, proposal.client_id)
    scope = PlanningScopeInputs(engagement_kind="greenfield", functional_areas=2, has_ux=False, rationale="Synthetic scope")
    request = ProposalWriterRequest(engagement_kind="greenfield", planning_scope_override=scope)
    price, snapshot, _, variant = gov._price(session, proposal, client, [], [], None, request, {})
    expected = price_planning_scope(scope, 150)
    assert snapshot["planning_table"]["fixed_fee"] == expected.fixed_fee and variant == "planning_fixed"
    assert "deposit" not in price.content.lower()
    with pytest.raises(RetiredVariantError):
        gov._price(session, proposal, client, [], [Campaign(name="Synthetic subscription", variant="thunderstaff_subscription")], None, ProposalWriterRequest(), {})


def test_msa_requires_opt_in_and_is_snapshotted(session, monkeypatch, tmp_path):
    from app.services import msa_template_service
    msa = tmp_path / "msa.md"; msa.write_text("# Contract terms\n\nOriginal unchanged terms.")
    monkeypatch.setattr(msa_template_service, "resolve_msa_path", lambda _filename, _organization=None: msa)
    proposal = seed(session); proposal.gov_attach_msa = True; proposal.msa_template = "msa.md"
    session.add(proposal); session.commit()
    _, draft = generate(session, proposal)
    msa.write_text("Changed later")
    assert draft.msa_text == "# Contract terms\n\nOriginal unchanged terms."
    assert "Original unchanged terms" in docs.render_preview_html(session, proposal.id)


LMI_AMOUNTS = [237744.72, 150940.00, 152040.00, 103581.26, 91420.00]
LMI_HOURS = [1485.90, 943.38, 950.25, 647.38, 571.38]


def _explicit_context(amounts=LMI_AMOUNTS, hours=LMI_HOURS, **extra):
    context = acme_context().model_dump()
    context["price_items"] = [
        {"item_id": f"M{i}", "description": f"Milestone {i}", "period": "Base", **({"amount": a} if a is not None else {}), **({"hours": h} if h is not None else {})}
        for i, (a, h) in enumerate(zip(amounts, hours), 1)
    ]
    context.update(extra)
    return context


def _no_llm(*args, **kwargs):
    raise AssertionError("explicit amounts must not call the estimator")


def test_explicit_fixed_price_amounts_render_exactly_with_explicit_duration(session, monkeypatch):
    proposal = seed(session)
    proposal.bid_context_json = json.dumps(_explicit_context(price_duration_weeks=22.53, price_finish="Wed 31 Mar 2027"))
    session.add(proposal); session.commit()
    monkeypatch.setattr(gov, "_call_json", _no_llm)
    client = session.get(Client, proposal.client_id)
    request = ProposalWriterRequest(pricing_method="fixed_price", billing_rate_override=160, target_budget=735725.98)
    price, snapshot, source, _ = gov._price(session, proposal, client, [], [], None, request, {})
    assert [r["Amount"] for r in price.table.rows] == ["$237,744.72", "$150,940.00", "$152,040.00", "$103,581.26", "$91,420.00"]
    assert [r["Item"] for r in price.table.rows] == ["M1", "M2", "M3", "M4", "M5"]
    first = price.table.rows[0]
    assert first["Rate / unit price"] == "$237,744.72" and "1,485.9 hour-equivalents" in first["Quantity / unit"]
    assert "/ hour" not in " ".join(r["Rate / unit price"] for r in price.table.rows)
    assert "Total: $735,725.98" in price.content and "fixed price" in price.content
    assert "22.53 weeks" in price.content and "Wed 31 Mar 2027" in price.content and "hours/week" not in price.content
    assert snapshot["cost_model"]["total_budget"] == 735725.98
    assert [m["estimate"] for m in snapshot["cost_model"]["milestones"]] == LMI_AMOUNTS
    record = session.get(PricingModel, __import__("uuid").UUID(source))
    assert record.total_project_budget == 735725.98


def test_explicit_amounts_win_over_existing_record_and_hours_are_optional(session, monkeypatch):
    proposal = seed(session)
    proposal.pricing_method = "fixed_price"
    proposal.bid_context_json = json.dumps(_explicit_context(amounts=[1000.01, 2000.02], hours=[None, None], price_finish="Fri 19 Feb 2027"))
    session.add(proposal); session.commit()
    monkeypatch.setattr(gov, "_call_json", _no_llm)
    _, draft = generate(session, proposal)
    price = next(s for s in draft.sections if s.id == "price_cost")
    assert [r["Amount"] for r in price.table.rows] == ["$1,000.01", "$2,000.02"]
    assert [r["Quantity / unit"] for r in price.table.rows] == ["1 milestone", "1 milestone"]
    assert "Total: $3,000.03" in price.content and "Fri 19 Feb 2027" in price.content
    assert "$18,000.00" not in price.content


def test_partial_or_non_fixed_explicit_amounts_are_rejected(session):
    proposal = seed(session)
    client = session.get(Client, proposal.client_id)
    proposal.bid_context_json = json.dumps(_explicit_context(amounts=[100.0, None], hours=[None, None]))
    with pytest.raises(ValueError, match="every price item"):
        gov._price(session, proposal, client, [], [], None, ProposalWriterRequest(pricing_method="fixed_price"), {})
    proposal.bid_context_json = json.dumps(_explicit_context(amounts=[100.0], hours=[None]))
    with pytest.raises(ValueError, match="fixed_price"):
        gov._price(session, proposal, client, [], [], None, ProposalWriterRequest(pricing_method="t_and_m"), {})


def test_explicit_duration_replaces_computed_weeks_in_estimated_pricing(session, monkeypatch):
    proposal = seed(session)
    proposal.bid_context_json = json.dumps(_explicit_context(amounts=[], hours=[], price_duration_weeks=22.53, price_finish="Wed 31 Mar 2027"))
    session.add(proposal); session.commit()
    estimate = PricingCostModel.model_validate({"billing_rate": 160, "recommended_weekly_hours": 204, "milestones": [{"milestone": "M1", "scope": "All", "hours": 4597.29, "estimate": 0}]})
    monkeypatch.setattr(gov, "_call_json", lambda prompt, model, request, role, **_: estimate)
    client = session.get(Client, proposal.client_id)
    price, _, _, _ = gov._price(session, proposal, client, [], [], None, ProposalWriterRequest(pricing_method="fixed_price", billing_rate_override=160), {})
    assert price.table.rows[0]["Amount"] == "$735,566.40" and price.table.rows[0]["Quantity / unit"] == "4597.29 hours"
    assert "Proposed duration: 22.53 weeks, finishing Wed 31 Mar 2027." in price.content
    assert "23 weeks" not in price.content and "hours/week" not in price.content


def test_explicit_amounts_are_not_silently_replaced_by_a_calculator_price(session, monkeypatch):
    # A planning (or Thunderstaff) calculator would otherwise price the table and drop the owner's amounts.
    proposal = seed(session)
    proposal.bid_context_json = json.dumps(_explicit_context(amounts=[5000.0], hours=[None]))
    monkeypatch.setattr(gov, "_call_json", _no_llm)
    client = session.get(Client, proposal.client_id)
    with pytest.raises(ValueError, match="Explicit price item amounts"):
        gov._price(session, proposal, client, [], [], None, ProposalWriterRequest(engagement_kind="audit"), {})


def test_explicit_amounts_raise_no_hours_times_rate_deterministic_issue(session, monkeypatch):
    from app.services.adversarial.packet import deterministic_checks
    proposal = seed(session)
    proposal.pricing_method = "fixed_price"
    proposal.bid_context_json = json.dumps(_explicit_context(price_duration_weeks=22.53))
    session.add(proposal); session.commit()
    monkeypatch.setattr(gov, "_call_json", _no_llm)
    run, _ = generate(session, proposal)
    raw = json.loads(run.output_json)
    issues = [i for i in deterministic_checks(raw) if not i.startswith("Gov review item:")]
    assert issues == []
    # The sum guard still applies to explicit amounts.
    raw["pricing_snapshot"]["cost_model"]["total_budget"] += 1
    assert "Milestone amounts do not sum to the quoted total." in deterministic_checks(raw)


def _gov_with_msa(session, monkeypatch, tmp_path, attach):
    from app.services import msa_template_service
    msa = tmp_path / "msa.md"
    msa.write_text("# Contract terms\n\nBetween Hoyack and {{client_legal_name}}, a {{client_entity_type}}.")
    monkeypatch.setattr(msa_template_service, "resolve_msa_path", lambda _filename, _organization=None: msa)
    proposal = seed(session); proposal.gov_attach_msa = attach; proposal.msa_template = "msa.md"
    session.add(proposal); session.commit()
    generate(session, proposal)
    return proposal


def test_gov_msa_with_missing_client_details_warns_and_never_blocks(session, monkeypatch, tmp_path):
    proposal = _gov_with_msa(session, monkeypatch, tmp_path, True)
    # The synthetic draft carries an unrelated '[Input needed: ...]' block, so export forced and check the MSA finding alone.
    record = docs.generate_markdown(session, proposal.id, force=True)
    report = json.loads(record.check_report_json)
    findings = report["findings"]
    assert "msa_placeholder" not in report["overridden"]
    assert [f["severity"] for f in findings if f["id"] == "msa_placeholder"] == ["warn"]


def test_gov_without_msa_attachment_has_no_msa_placeholder_finding(session, monkeypatch, tmp_path):
    proposal = _gov_with_msa(session, monkeypatch, tmp_path, False)
    record = docs.generate_markdown(session, proposal.id, force=True)
    assert "msa_placeholder" not in {f["id"] for f in json.loads(record.check_report_json)["findings"]}


def _msa_findings(record):
    return [f for f in json.loads(record.check_report_json)["findings"] if f["id"] == "msa_placeholder"]


def test_gov_msa_placeholders_stay_frozen_when_the_client_is_filled_later(session, monkeypatch, tmp_path):
    proposal = _gov_with_msa(session, monkeypatch, tmp_path, True)
    before = _msa_findings(docs.generate_markdown(session, proposal.id, force=True))
    assert len(before) == 1
    assert "entity" in json.dumps(before).lower() or "company" in json.dumps(before).lower()
    client = session.get(Client, proposal.client_id)
    client.entity_type = "limited liability company"; client.formation_jurisdiction = "Delaware"; client.address = "1 Main St, Springfield"
    session.add(client); session.commit()
    after = _msa_findings(docs.generate_markdown(session, proposal.id, force=True))
    # The printed contract text is frozen, so the warning still lists what that text printed as generic words.
    assert after == before


def test_gov_draft_without_msa_placeholders_field_exports_without_the_finding(session, monkeypatch, tmp_path):
    from app.services.proposal_writer_service import latest_proposal_draft
    proposal = _gov_with_msa(session, monkeypatch, tmp_path, True)
    run = session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id).order_by(AgentRun.created_at.desc())).first()
    raw = json.loads(run.output_json)
    assert raw["msa_placeholders"]
    raw.pop("msa_placeholders")
    run.output_json = json.dumps(raw); session.add(run); session.commit()
    assert latest_proposal_draft(session, proposal.id).msa_placeholders == []
    assert _msa_findings(docs.generate_markdown(session, proposal.id, force=True)) == []


def test_gov_cost_without_a_rate_refuses_before_the_model(session, monkeypatch):
    from app.services.commercial import BILLING_RATE_MISSING
    from tests.settings_fixtures import seed_hoyack_settings, with_commercial

    seed_hoyack_settings(session)
    with_commercial(session, default_billing_rate=None)  # no organization default either (step 5: it is a setting)
    proposal = seed(session)
    monkeypatch.setattr(gov, "_call_json", lambda *a, **k: pytest.fail("gov.cost was called"))
    with pytest.raises(ValueError, match=BILLING_RATE_MISSING):
        gov._price(session, proposal, None, [], [], None, ProposalWriterRequest(pricing_method="t_and_m"), {})
    estimate = PricingCostModel.model_validate({"milestones": [{"milestone": "M1", "scope": "All", "hours": 10, "estimate": 0}]})
    monkeypatch.setattr(gov, "_call_json", lambda prompt, model, request, role, **_: estimate)
    price, _, _, _ = gov._price(session, proposal, None, [], [], None, ProposalWriterRequest(pricing_method="t_and_m", billing_rate_override=180), {})
    assert "$1,800.00" in json.dumps(price.table.rows)


def test_gov_evidence_and_prose_carry_no_internal_ids(session):
    proposal = seed(session)
    run, draft = generate(session, proposal)
    assert [d["source"] for d in json.loads(run.input_json)["evidence"]["discovery"]] == ["Discovery Q1"]
    from app.services.gov_document_service import _body
    section = next(s for s in draft.sections if s.id == "technical_approach")
    section.content = "See qualifications_past_performance for the team."
    labels = {"qualifications_past_performance": "8. Qualifications and Relevant Past Performance"}
    assert _body(section, labels).startswith("See 8. Qualifications and Relevant Past Performance for the team.")
    matrix = next(s for s in draft.sections if s.id == "requirements_matrix")
    matrix.table.rows[0]["Source"] = "QA:ef0e1d35-1111-2222-3333-444455556666"
    assert "QA:" not in _body(matrix, {}) and "Discovery notes" in _body(matrix, {})


def test_gov_saved_discovery_ids_are_hidden_in_prose_and_table_cells(session, tmp_path):
    """Legacy writer citations are presentation-only across Markdown, PDF HTML and Word."""
    from app.services import gov_document_service as exports
    from docx import Document

    proposal = seed(session)
    _, draft = generate(session, proposal)
    source = "QA:ef0e1d35-4720-4b2c-a432-6aa5e97da792"
    section = next(s for s in draft.sections if s.id == "technical_approach")
    section.content = f"Source: {source}. QA: quality assurance remains in scope."
    matrix = next(s for s in draft.sections if s.id == "requirements_matrix")
    matrix.content = f"The input (Source: {source}) establishes the requirements."
    matrix.table.rows[0]["Source"] = f"Discovery ({source.upper()})"
    matrix.table.rows[0]["Requirement"] = f"As requested in {source}, preserve the audit trail."
    before = draft.model_dump_json()
    client = session.get(Client, proposal.client_id)
    markdown = exports.markdown(draft, proposal, client)
    html = exports.preview(draft, proposal, client)
    path = tmp_path / "legacy-discovery.docx"
    exports._docx(draft, proposal, client, path)
    doc = Document(path)
    word = "\n".join([p.text for p in doc.paragraphs] +
                     [c.text for table in doc.tables for row in table.rows for c in row.cells])
    for rendered in (markdown, html, word):
        assert source.lower() not in rendered.lower()
        assert "Source: Discovery notes" in rendered
        assert "Discovery (Discovery notes)" in rendered
        assert "As requested in Discovery notes" in rendered
        assert "QA: quality assurance remains in scope." in rendered
    assert draft.model_dump_json() == before


@pytest.mark.parametrize("rate", [None, 0])
def test_gov_write_without_a_rate_is_a_4xx_and_calls_no_model(session, monkeypatch, rate):
    """OI-RATE through the route: no client rate, no override and no organization default is a 422 naming the setting
    (BillingRateMissing), and a rate of 0 (prices not shown) is a 422 asking for a price. gov.cost never runs."""
    from app.api.deps import get_session
    from app.main import app
    from app.services.commercial import BILLING_RATE_MISSING
    from tests.settings_fixtures import seed_hoyack_settings, with_commercial

    seed_hoyack_settings(session)
    with_commercial(session, default_billing_rate=None)  # no organization default either (step 5: it is a setting)
    proposal = seed(session)
    client = session.get(Client, proposal.client_id)
    # No authoritative existing quote: this scenario must obtain a new hourly price.
    for existing in session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).all():
        session.delete(existing)
    client.billing_rate = rate
    session.add(client); session.commit()
    monkeypatch.setattr(gov, "_call_json", lambda *a, **k: pytest.fail("a gov model call ran"))
    app.dependency_overrides[get_session] = lambda: session
    try:
        response = TestClient(app).post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal", json={})
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 422
    assert response.json()["detail"] == (BILLING_RATE_MISSING if rate is None else str(gov.BidNeedsPrice()))


def test_gov_cost_asks_for_effort_high(session, monkeypatch):
    proposal = seed(session)
    proposal.bid_context_json = json.dumps(_explicit_context(amounts=[], hours=[]))
    session.add(proposal); session.commit()
    seen = {}
    estimate = PricingCostModel.model_validate({"billing_rate": 160, "milestones": [{"milestone": "M1", "scope": "All", "hours": 100, "estimate": 0}]})
    monkeypatch.setattr(gov, "_call_json", lambda prompt, model, request, role, **kw: seen.update(kw, role=role) or estimate)
    gov._price(session, proposal, session.get(Client, proposal.client_id), [], [], None,
               ProposalWriterRequest(pricing_method="fixed_price", billing_rate_override=160), {})
    assert seen["role"] == "pricing" and seen["reasoning_effort"] == "high"


def test_gov_cover_prints_the_company_profile_author(session):
    """Owner ruling 2026-11-17: "Prepared by" is the vendor's own name, stated once in the company profile. A new Gov draft
    stores no copy of it, and a draft saved earlier with a name frozen into its cover (here the client's contact, as one live
    proposal row held) still exports the profile's name."""
    from app.services import company_profile

    proposal = seed(session)
    proposal.prepared_by = "Alex Example"  # the legacy column
    session.add(proposal); session.commit()
    company_profile.save_profile(session, company_profile.DEFAULT_PROFILE.model_copy(update={"prepared_by": "Hoyack Bid Desk"}))
    run, draft = generate(session, proposal)
    assert "prepared_by" not in draft.cover
    raw = json.loads(run.output_json)
    raw["cover"]["prepared_by"] = "Alex Example"
    run.output_json = json.dumps(raw)
    session.add(run); session.commit()
    markdown = document_storage.resolve(docs.generate_markdown(session, proposal.id, force=True).storage_key).read_text()
    word = Document(document_storage.resolve(docs.generate_docx(session, proposal.id, force=True).storage_key))
    for output in [markdown, docs.render_preview_html(session, proposal.id), "\n".join(p.text for p in word.paragraphs)]:
        assert "Prepared by: Hoyack Bid Desk" in output and "Prepared by: Alex Example" not in output


def test_a_retired_campaign_allows_gov_narrative_regeneration_and_refuses_the_price_section(session, monkeypatch):
    proposal = seed(session)
    generate(session, proposal)
    retired = Campaign(name="Synthetic subscription", variant="thunderstaff_subscription")
    monkeypatch.setattr(pws, "_proposal_campaigns", lambda _: [retired])
    monkeypatch.setattr(gov, "_generate_narrative", lambda *a, **k: GovNarrative(
        sections=[GovSection(id="technical_approach", content="Revised technical response.")]))
    run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="technical_approach"))
    assert parse_draft(json.loads(run.output_json)).template_key == "gov"
    assert len(session.exec(select(AgentRun)).all()) == 2
    with pytest.raises(RetiredVariantError, match="Synthetic subscription"):
        pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="price_cost"))
    assert len(session.exec(select(AgentRun)).all()) == 2


def test_gov_evidence_carries_the_organizations_facts(session):
    """OD-5: the formal RFP writer receives the workspace's facts as company_facts."""
    from app.services import settings_store
    from app.services.company_profile import get_profile, save_profile
    save_profile(session, get_profile(session, None).model_copy(update={"facts": ["ISO 27001 certified since 2021."]}))
    proposal = seed(session)
    run, _ = generate(session, proposal)
    evidence = json.loads(run.input_json)["evidence"]
    assert evidence["company_facts"] == ["ISO 27001 certified since 2021."]
    assert settings_store.get_org_settings(session, proposal).writer.facts == evidence["company_facts"]
    assert {"proposal", "buyer", "notes", "discovery", "bid_context", "campaign_scope", "constraints"} <= set(evidence)


def test_gov_freezes_multiple_contract_attachments_and_gaps(session):
    from app.models import ContractTemplate
    from app.services import gov_document_service, proposal_contracts

    proposal = seed(session)
    proposal.gov_attach_msa = True
    entries = [ContractTemplate(title=title, kind=kind, filename=title + ".md", body_markdown=body) for title, kind, body in [
        ("Services", "msa", "For {{client_legal_name}}."),
        ("Privacy", "nda", "For {{client_entity_type}}. Other {{unknown_field}}."),
    ]]
    session.add_all(entries)
    session.flush()
    proposal_contracts.set_contracts(session, proposal, [row.id for row in entries])
    session.commit()
    from app.services.adversarial import packet, revision

    run, draft = generate(session, proposal)
    raw = json.loads(run.output_json)
    evidence = packet.build_packet(session, proposal, raw, str(run.id))
    assert "The selected contract attachment is unavailable." not in evidence["source_policy"]["missing_evidence"]
    assert "omitted" in revision._draft_view(raw)["contract_attachments"][0]["text"]
    assert [entry.kind for entry in draft.contract_attachments] == ["msa", "nda"]
    assert [title for _, title, _ in gov_document_service._export_parts(draft)[-2:]] == [
        "Contract Attachment: Services", "Contract Attachment: Privacy"]
    entries[1].body_markdown = "New terms."
    session.commit()
    assert "New terms." not in docs.render_preview_html(session, proposal.id)
    record = docs.generate_markdown(session, proposal.id, force=True)
    report = json.loads(record.check_report_json)
    assert [(f["id"], f["section"]) for f in report["findings"] if f["id"].startswith("msa_")] == [
        ("msa_missing", "Privacy"), ("msa_placeholder", "Privacy")]


def test_gov_attach_without_selection_fails_clearly(session):
    proposal = seed(session)
    proposal.gov_attach_msa = True
    session.commit()
    with pytest.raises(ValueError, match="Include at least one contract on this bid before attaching contracts"):
        generate(session, proposal)


# The firm's rate prices a bid, never a rate the AI wrote

def _ai_estimate(rate=150, **over):
    """120 hours as the AI prices them at `rate`, with its own price in the notes."""
    return PricingCostModel.model_validate({"billing_rate": rate, "recommended_weekly_hours": 15, "weekly_burn": 15 * rate, "timeline_weeks": 8, "total_hours": 120, "total_budget": 120 * rate, "milestones": [
        {"milestone": "Build", "scope": "Read the attachments.", "hours": 80, "estimate": 80 * rate, "notes": f"One mailbox. 80 hours at ${rate} an hour."},
        {"milestone": "Train", "scope": "One session.", "hours": 40, "estimate": 40 * rate, "notes": f"The ${40 * rate:,} covers the guide."}], **over})


def _bid(session, rate, **request):
    proposal = session.exec(select(Proposal)).one()
    client = session.get(Client, proposal.client_id)
    client.billing_rate = rate
    session.commit()
    newest = session.exec(select(PricingModel).order_by(PricingModel.created_at.desc())).first()
    price, snapshot, source, _ = gov._price(session, proposal, client, [], [], newest, ProposalWriterRequest(**request), {})
    return price, snapshot, session.get(PricingModel, UUID(source))


def test_a_fresh_bid_estimate_keeps_no_price_the_ai_wrote(session, monkeypatch):
    seed(session)
    monkeypatch.setattr(gov, "_call_json", lambda *a, **k: _ai_estimate())
    price, _, _ = _bid(session, 100, billing_rate_override=100)
    assert [(r["Amount"], r["Assumptions"]) for r in price.table.rows] == [("$8,000.00", "One mailbox."), ("$4,000.00", "")]


def _save(session, cost, model_type="ai_cost_model"):
    return pws._save_ai_cost_model(session, session.exec(select(Proposal)).one().id, cost)


def test_a_bid_prices_the_hours_of_a_saved_ai_estimate_at_the_firms_rate(session, monkeypatch):
    """The saved row holds the $150 an earlier AI reply named. It asks no model again: the hours stay."""
    seed(session)
    monkeypatch.setattr(gov, "_call_json", _no_llm)
    old = _save(session, _ai_estimate())
    price, snapshot, record = _bid(session, 100)
    assert [(r["Quantity / unit"], r["Rate / unit price"], r["Amount"]) for r in price.table.rows] == [
        ("80 hours", "$100.00 / hour", "$8,000.00"), ("40 hours", "$100.00 / hour", "$4,000.00")]
    assert "$12,000.00" in price.content and "$150" not in price.model_dump_json() and "$18,000" not in price.model_dump_json()
    assert snapshot["cost_model"]["total_budget"] == 12000
    assert record.id != old.id and (record.hourly_rate, record.total_project_budget) == (100, 12000)
    # Generated again after the client's rate changed, it follows the rate.
    price, _, record = _bid(session, 120)
    assert "$14,400.00" in price.content and record.hourly_rate == 120


def test_a_saved_price_nobody_worked_out_at_an_ai_rate_stays(session, monkeypatch):
    """The owner's own amounts, and an estimate already at the firm's rate or in a workspace without one."""
    from app.services.commercial import BillingRateMissing

    seed(session)
    monkeypatch.setattr(gov, "_call_json", _no_llm)
    assert "$18,000.00" in _bid(session, 100)[0].content  # the T&M estimate a person saved at $150
    saved = _save(session, _ai_estimate(100))
    price, snapshot, record = _bid(session, 100)
    assert record.id == saved.id and "record" in snapshot and "$100 an hour" in price.table.rows[0]["Assumptions"]
    def no_rate(*_):
        raise BillingRateMissing()
    with monkeypatch.context() as patched:
        patched.setattr("app.services.commercial.resolve_billing_rate", no_rate)
        assert _bid(session, None)[2].id == saved.id
    explicit = _save(session, _ai_estimate(150, constraint_rationale=gov.EXPLICIT_AMOUNTS_RATIONALE))
    assert _bid(session, 100)[2].id == explicit.id


def test_a_bid_at_zero_does_not_print_a_saved_ai_estimate(session, monkeypatch):
    """0 means "do not show prices". A bid needs some, so it asks for them; the amounts a person typed still print."""
    seed(session)
    monkeypatch.setattr(gov, "_call_json", _no_llm)
    _save(session, _ai_estimate(130))
    with pytest.raises(gov.BidNeedsPrice, match="needs a price schedule"):
        _bid(session, 0)
    explicit = _save(session, _ai_estimate(150, constraint_rationale=gov.EXPLICIT_AMOUNTS_RATIONALE))
    assert _bid(session, 0)[2].id == explicit.id
