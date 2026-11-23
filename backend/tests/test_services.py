import json
import re
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine

from app.models import Campaign, Client, PricingModel, Proposal, QARecord
from app.schemas.pricing import TAndMPricingRequest
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalDraftUpdate, ProposalWriterRequest
from docx import Document

from app.api.routes.campaigns import delete_campaign, get_campaign
from app.api.routes.msa_templates import preview_template, rename_template
import app.services.document_storage as document_storage
import app.services.msa_template_service as msa_template_service
from app.services.document_service import LOGO_PATH, _markdown_to_print_html, _populate_msa_customer_fields, generate_docx, generate_markdown
from app.services.pricing_service import create_t_and_m_pricing
import app.services.proposal_writer_service as proposal_writer_service
from tests.settings_fixtures import HOYACK_SETTINGS


def _no_gateway(_config):
    """Stands in for the unreachable gateway so the writer takes its deterministic fallback at once."""
    raise RuntimeError("no gateway in tests")


@pytest.fixture
def msa_docs(tmp_path, monkeypatch) -> Path:
    """Stand-ins for the three MSA templates these document tests select, in a temporary template directory.

    The real templates are the owner's contracts in the repo's gitignored docs/ (the directory msa_template_service
    resolves from the repo root; Docker mounts it read-only at /docs), so a checkout without them resolves nothing and
    every export prints "MSA template not found." Each stand-in keeps the line or table the test looks for: the
    default's closing clause, the owned-project clause that only that template carries, and MSA-2024's signature
    table, whose header cell "Hoyack LLC" is what marks it as the signature table in the Word export.
    """
    monkeypatch.setattr(msa_template_service, "DOCS_DIR", tmp_path)
    parties = "This Master Services Agreement is by and between Hoyack LLC and Customer.\n\n"
    closing = "IN WITNESS WHEREOF, the parties have executed this Agreement as of the Effective Date.\n"
    (tmp_path / "MSA-2026.md").write_text("# **Master Services Agreement**\n\n" + parties + closing, encoding="utf-8")
    (tmp_path / "MSA - Owned Project.md").write_text(
        "# **Master Services Agreement**\n\n" + parties
        + "All work product shall remain the exclusive property of Hoyack until the final invoice is paid.\n\n" + closing,
        encoding="utf-8",
    )
    (tmp_path / "MSA-2024.md").write_text(
        "# **Master Services Agreement**\n\n" + parties + closing + "\n"
        "| Customer | Hoyack LLC |\n| --- | --- |\n| Signature: | Signature: |\n| Name: | Name: Brandon Cross |\n",
        encoding="utf-8",
    )
    return tmp_path


def test_proposal_service_flow(monkeypatch, msa_docs) -> None:
    monkeypatch.setattr(proposal_writer_service, "_prepare_hermes", _no_gateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme", contact_name="Alex")
        session.add(client)
        session.commit()
        session.refresh(client)

        proposal = Proposal(client_id=client.id, title="Acme Automation Proposal")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)

        session.add(
            QARecord(
                proposal_id=proposal.id,
                section="overview",
                question_key="what_need_to_accomplish",
                question="What do they need to accomplish?",
                answer="They need to automate manual intake and reporting.",
            )
        )
        session.commit()

        pricing = create_t_and_m_pricing(
            session,
            proposal.id,
            TAndMPricingRequest(sprint_blocks=1, hourly_rate=125, deposit_percentage=0.25),
        )
        assert pricing.total_project_budget == 12500

        writer_run = proposal_writer_service.run_proposal_writer(
            session,
            proposal.id,
            ProposalWriterRequest(target_budget=6000, force_llm=False),
        )
        assert writer_run.agent_name == "proposal_writer"

        document = generate_markdown(session, proposal.id, force=True)
        text = open(document_storage.resolve(document.storage_key), encoding="utf-8").read()
        assert document.format == "md"
        assert document.filename.endswith(".md")
        # The logo is referenced relative to the export's directory (tmp_path here, conftest).
        logo = text.split('<img src="', 1)[1].split('"', 1)[0]
        assert not Path(logo).is_absolute() and (document_storage.root() / logo).resolve() == LOGO_PATH.resolve()
        assert "Table of Contents" in text
        assert "| Milestone | Scope | Hours | Estimate | Notes |" in text
        assert "$6,000" in text
        assert "Research & Validation Tasks" not in text
        assert "Master Services Agreement" in text
        assert "IN WITNESS WHEREOF" in text


def test_markdown_uses_selected_msa_template(monkeypatch, msa_docs) -> None:
    monkeypatch.setattr(proposal_writer_service, "_prepare_hermes", _no_gateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme", contact_name="Alex")
        session.add(client)
        session.commit()
        session.refresh(client)

        proposal = Proposal(
            client_id=client.id,
            title="Owned MSA Proposal",
            msa_template="MSA - Owned Project.md",
        )
        session.add(proposal)
        session.commit()
        session.refresh(proposal)

        document = generate_markdown(session, proposal.id, force=True)
        text = open(document_storage.resolve(document.storage_key), encoding="utf-8").read()

        assert "shall remain the exclusive property of Hoyack" in text


def _proposal_with_stale_author(session: Session) -> Proposal:
    """A proposal whose legacy prepared_by column holds another name, as one live row held its client's contact."""
    client = Client(company_name="Acme")
    session.add(client)
    session.commit()
    session.refresh(client)
    proposal = Proposal(client_id=client.id, title="Candidate Proposal", prepared_by="James Rutland", msa_template="")
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal


def _docx_text(document: Document) -> list[str]:
    cells = [cell.text for table in document.tables for row in table.rows for cell in row.cells]
    return [paragraph.text for paragraph in document.paragraphs] + cells


@pytest.mark.parametrize("stored, printed", [(None, "Brandon Cross"), ("Hoyack Proposals Desk", "Hoyack Proposals Desk")])
def test_cover_and_history_author_come_from_the_company_profile(monkeypatch, msa_docs, stored, printed) -> None:
    """Owner ruling 2026-11-17: "Prepared by" is the vendor's own name, stated once in the company profile. The Markdown,
    the print HTML and the Word file all print it, and the proposal row's legacy column changes none of them."""
    from app.services import company_profile
    from app.services.document_service import render_preview_html

    monkeypatch.setattr(proposal_writer_service, "_prepare_hermes", _no_gateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        if stored:
            company_profile.save_profile(session, company_profile.DEFAULT_PROFILE.model_copy(update={"prepared_by": stored}))
        proposal = _proposal_with_stale_author(session)
        history_row = f"| {proposal.version} | {printed} | Initial Draft |"

        markdown = generate_markdown(session, proposal.id, force=True)
        text = open(document_storage.resolve(markdown.storage_key), encoding="utf-8").read()
        assert f"Prepared by: {printed}" in text and history_row in text
        assert "James Rutland" not in text

        html = render_preview_html(session, proposal.id)
        assert f"Prepared by: {printed}" in html and f"<td>{printed}</td>" in html
        assert "James Rutland" not in html

        word = Document(document_storage.resolve(generate_docx(session, proposal.id, force=True).storage_key))
        history = next(table for table in word.tables if [cell.text for cell in table.rows[0].cells][:3] == ["Date", "Version", "Author"])
        assert f"Prepared by: {printed}" in [paragraph.text for paragraph in word.paragraphs]
        assert history.rows[1].cells[2].text == printed
        assert not any("James Rutland" in value for value in _docx_text(word))


def test_docx_cover_and_footer_follow_document_rules(monkeypatch, msa_docs) -> None:
    monkeypatch.setattr(proposal_writer_service, "_prepare_hermes", _no_gateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme", contact_name="Alex")
        session.add(client)
        session.commit()
        session.refresh(client)

        proposal = Proposal(client_id=client.id, title="Acme Automation Proposal", msa_template="MSA-2024.md")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)

        document = generate_docx(session, proposal.id, force=True)
        doc = Document(document_storage.resolve(document.storage_key))
        paragraphs = [paragraph.text for paragraph in doc.paragraphs]

        assert "Prepared by: Brandon Cross" in paragraphs
        assert any("Hoyack, LLC\n118 Broadway\nSuite 221\nSan Antonio, Texas 78205" == text for text in paragraphs)
        assert doc.sections[0].different_first_page_header_footer
        footer_xml = doc.sections[0].footer._element.xml
        assert "PAGE" in footer_xml
        assert "NUMPAGES" in footer_xml
        # The TOC is Word's own field (WS13); its cached entries list the front matter and the sections.
        assert "Document Version History" in [p.text for p in doc.paragraphs if p.style.name == "TOC 1"]
        assert any(table.cell(0, 1).text == "Hoyack LLC" for table in doc.tables if len(table.rows[0].cells) > 1)
        assert not any("Table of contents will update when opened in Word." in paragraph.text for paragraph in doc.paragraphs)


def test_print_html_toc_renders_page_numbers(tmp_path) -> None:
    source = tmp_path / "proposal.md"
    source.write_text(
        "# Proposal\n\n"
        "# Table of Contents\n\n"
        "- [Overview & Objectives](#overview--objectives)\n"
        "- [Pricing](#pricing)\n\n"
        "# Overview & Objectives\n\nOverview text.\n\n"
        "# Pricing\n\nPricing text.\n",
        encoding="utf-8",
    )

    html = _markdown_to_print_html(source, toc_pages={"Overview & Objectives": 4, "Pricing": 8})

    assert '<table class="toc-table">' in html
    # The rows carry the rendered section numbers (WS13); the page numbers are the ones passed in.
    assert "<td>1  Overview &amp; Objectives</td><td>4</td>" in html
    assert "<td>2  Pricing</td><td>8</td>" in html


def test_msa_customer_fields_are_populated_without_entity_type() -> None:
    client = Client(company_name="Finishing Touches", address="123 Main St\nSan Antonio, TX 78205")
    template = (
        'This Master Services Agreement (the “Agreement”), dated as of \\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_ '
        '(the “Effective Date”), is by and between Hoyack LLC, a TEXAS LLC with offices located at '
        '118 Broadway, \\#221, San Antonio TX 78205 (“Hoyack”), and \\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_, '
        'a \\_\\_\\_\\_\\_\\_\\_\\_  \\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_ with offices located at '
        '\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_ (“Customer”).'
    )

    populated = _populate_msa_customer_fields(template, client)

    assert "and Finishing Touches, a \\_\\_\\_\\_\\_\\_\\_\\_" in populated
    assert "with offices located at 123 Main St San Antonio, TX 78205 (“Customer”)" in populated
    assert "dated as of \\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_" in populated
    signature_template = "| Customer | Hoyack LLC |\n| :---- | :---- |\n| Name: ____ | Name: Brandon Cross |"
    signature = _populate_msa_customer_fields(signature_template, client)
    assert "| Finishing Touches | Hoyack LLC |" in signature


def test_client_facing_draft_sanitizes_internal_pricing_language() -> None:
    draft = ProposalDraft(
        overview_objectives="The current pricing record should not be used for this first phase because it conflicts. Use the scoped process mapping phase.",
        issues_you_face="The existing estimate conflicts with the constraints. The workflow still needs a narrow first pass.",
        solutions_that_define_success="Build around one approved workflow.",
        scope_limitations=["The original estimate should not be sent to the client. Keep the phase narrow."],
        pricing="The existing pricing record should not be sent. Phase 1 is billed at $99/hour for 15-20 hours.",
        executive_summary="The 100-hour default is internal. Start with one contained phase.",
        adversarial_estimate_notes=["Internal notes may retain conflicts."],
        research_plan=["Validate the workflow."],
    )

    sanitized = proposal_writer_service._sanitize_client_facing_draft(draft)

    client_text = "\n".join(
        [
            sanitized.overview_objectives,
            sanitized.issues_you_face,
            sanitized.solutions_that_define_success,
            "\n".join(sanitized.scope_limitations),
            sanitized.pricing,
            sanitized.executive_summary,
            "\n".join(sanitized.research_plan),
        ]
    )
    assert "current pricing record" not in client_text
    assert "existing estimate" not in client_text
    assert "existing pricing record" not in client_text
    assert "original estimate" not in client_text
    assert "100-hour" not in client_text
    assert "$99/hour" in client_text
    assert "15-20 hours" in client_text


def test_print_html_unescapes_msa_fillable_blanks(tmp_path) -> None:
    source = tmp_path / "proposal.md"
    source.write_text(
        '# **Master Services Agreement**\n\n'
        'This Agreement, dated as of \\_\\_\\_\\_\\_ (the "Effective Date"), '
        'with offices located at 118 Broadway, \\#221.\n',
        encoding="utf-8",
    )

    html = _markdown_to_print_html(source)

    assert "dated as of _____" in html
    assert "118 Broadway, #221" in html
    assert "\\_\\_\\_\\_\\_" not in html
    assert "\\#221" not in html


def test_executive_summary_gets_gratitude_reassurance_and_cta() -> None:
    draft = ProposalDraft(
        overview_objectives="Overview",
        issues_you_face="Issues",
        solutions_that_define_success="Solutions",
        scope_limitations=["One focused workflow."],
        pricing="Hourly pricing.",
        executive_summary="This project starts with one controlled automation workflow.",
        adversarial_estimate_notes=[],
        research_plan=[],
    )
    client = Client(company_name="Acme", contact_name="Alex Rivera")

    strengthened = proposal_writer_service._strengthen_executive_summary(draft, client)

    assert strengthened.executive_summary.startswith("Alex,\n\nThank you for the opportunity to put this proposal together for Acme.")
    assert "I'm the right partner" in strengthened.executive_summary
    assert not re.search(r"\b(?:we|our|us)\b", strengthened.executive_summary, re.IGNORECASE)
    assert "The next step is straightforward" in strengthened.executive_summary
    assert "approve this proposal" in strengthened.executive_summary
    assert strengthened.executive_summary.endswith(
        "-Brandon Cross\n"
        "CEO, Hoyack LLC\n"
        "brandon@hoyack.com\n"
        "(210)639-8324 - Cell\n"
        "(512) 967-3270 - Office\n\n"
        "Schedule a meeting:\n"
        "https://calendly.com/hoyack"
    )


def test_pricing_terms_are_added_once() -> None:
    draft = ProposalDraft(
        overview_objectives="Overview",
        issues_you_face="Issues",
        solutions_that_define_success="Solutions",
        scope_limitations=["One focused workflow."],
        pricing=(
            "| Milestone | Scope | Estimate | Notes |\n"
            "| --- | --- | --- | --- |\n"
            "| Discovery | Review workflow. | Billed hourly at approved rate | First phase only. |"
        ),
        executive_summary="Approve the proposal to start.",
        adversarial_estimate_notes=[],
        research_plan=[],
    )

    finalized = proposal_writer_service._finalize_client_facing_draft(draft, Client(company_name="Acme", contact_name="Alex"), commercial=HOYACK_SETTINGS.commercial)

    assert finalized.pricing.count("Payment terms:") == 1
    assert "20% of the approved project budget up front as a project deposit" in finalized.pricing
    assert "invoice monthly based on time accrued" in finalized.pricing


def test_pricing_model_renders_client_facing_milestone_table_and_stores_tasks() -> None:
    draft = ProposalDraft(
        overview_objectives="Overview",
        issues_you_face="Issues",
        solutions_that_define_success="Solutions",
        scope_limitations=["One focused workflow."],
        pricing="",
        executive_summary="Approve the proposal to start.",
        adversarial_estimate_notes=[],
        research_plan=[],
        pricing_model=PricingCostModel(
            billing_rate=150,
            recommended_weekly_hours=15,
            milestones=[
                {
                    "milestone": "Workflow mapping",
                    "scope": "Confirm inputs, handoffs, and approval points.",
                    "tasks": [
                        {"task": "Review source files", "hours": 6, "notes": "Internal"},
                        {"task": "Map target workflow", "hours": 14, "notes": "Internal"},
                    ],
                    "hours": 20,
                    "estimate": 3000,
                    "notes": "First constrained milestone.",
                }
            ],
            deferred_items=["Vendor-site crawling"],
            constraint_rationale="Scope kept inside first-phase expectations.",
        ),
    )

    finalized = proposal_writer_service._finalize_client_facing_draft(draft, Client(company_name="Acme", contact_name="Alex", billing_rate=150), commercial=HOYACK_SETTINGS.commercial)

    assert "| Milestone | Scope | Hours | Estimate | Notes |" in finalized.pricing
    assert "| Workflow mapping | Confirm inputs, handoffs, and approval points. | 20 | $3,000 | First constrained milestone. |" in finalized.pricing
    assert "| Blended billing rate | $150/hr |" in finalized.pricing
    assert "| Recommended weekly burn | 15 hrs/week ($2,250/week) |" in finalized.pricing
    assert "Review source files" not in finalized.pricing
    assert finalized.pricing_model is not None
    assert finalized.pricing_model.total_hours == 20
    assert finalized.pricing_model.total_budget == 3000


def test_ai_cost_model_is_persisted_to_pricing_model() -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Unused")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Placeholder")
        session.add(proposal)
        session.commit()
        proposal_id = proposal.id
        cost_model = PricingCostModel(
            billing_rate=125,
            recommended_weekly_hours=15,
            weekly_burn=1875,
            timeline_weeks=2,
            total_hours=30,
            total_budget=3750,
            milestones=[
                {
                    "milestone": "Discovery",
                    "scope": "Review workflow.",
                    "tasks": [{"task": "Interview review", "hours": 10}],
                    "hours": 30,
                    "estimate": 3750,
                    "notes": "Constrained milestone.",
                }
            ],
            deferred_items=["Downstream automation"],
            constraint_rationale="Fits available first phase.",
        )

        record = proposal_writer_service._save_ai_cost_model(session, proposal_id, cost_model)

        assert record is not None
        assert record.model_type == "ai_cost_model"
        assert record.hourly_rate == 125
        assert record.estimated_hours == 30
        assert record.total_project_budget == 3750
        assert record.deposit_percentage == 0.20
        outputs = json.loads(record.value_outputs_json)
        assert outputs["milestones"][0]["tasks"][0]["task"] == "Interview review"


def test_campaign_context_block_renders_structured_guidance() -> None:
    campaign = Campaign(
        name="AI Automation",
        philosophy="Start with one practical workflow.",
        voice_and_tone="Founder-led and confident.",
        target_client_profile="SMB operators drowning in manual work.",
        win_themes_json=json.dumps(["Controlled delivery units", "Founder-led accountability"]),
        tools_json=json.dumps(["CrewAI", "Microsoft 365"]),
        workflow_schema_json=json.dumps({"base_harness_setup_hours_per_agent": 4}),
        default_deliverables_json=json.dumps(["Base AI harness installed"]),
        default_exclusions_json=json.dumps(["Data migration"]),
        default_pricing_table_json=json.dumps(
            [{"milestone": "Base AI Harness Setup", "scope": "Install harness", "hours": 4, "estimate": 500, "notes": "Per agent"}]
        ),
    )

    block = proposal_writer_service._campaign_context_block([campaign])

    assert "Campaign: AI Automation" in block
    assert "Philosophy: Start with one practical workflow." in block
    assert "Voice & tone" in block and "Founder-led and confident." in block
    assert "- Controlled delivery units" in block
    assert "base_harness_setup_hours_per_agent: 4" in block
    assert "| Base AI Harness Setup | Install harness | 4 | 500 | Per agent |" in block
    assert "- Base AI harness installed" in block
    assert "- Data migration" in block


def test_campaign_context_block_handles_no_campaign() -> None:
    assert proposal_writer_service._campaign_context_block([]) == "No campaign selected for this proposal."


def test_get_campaign_returns_404_when_missing() -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        campaign = Campaign(name="Solo")
        session.add(campaign)
        session.commit()
        session.refresh(campaign)

        assert get_campaign(campaign.id, session).name == "Solo"

        from uuid import uuid4

        with pytest.raises(HTTPException) as exc:
            get_campaign(uuid4(), session)
        assert exc.value.status_code == 404


def test_delete_campaign_blocks_when_in_use() -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        session.refresh(client)

        unused = Campaign(name="Unused")
        used = Campaign(name="Used")
        session.add(unused)
        session.add(used)
        session.commit()
        session.refresh(unused)
        session.refresh(used)

        session.add(
            Proposal(client_id=client.id, title="Has Campaign", campaign_ids_json=json.dumps([str(used.id)]))
        )
        session.commit()

        # In use -> 409
        with pytest.raises(HTTPException) as exc:
            delete_campaign(used.id, session)
        assert exc.value.status_code == 409
        assert session.get(Campaign, used.id) is not None

        # Unused -> deletes
        result = delete_campaign(unused.id, session)
        assert result["status"] == "deleted"
        assert session.get(Campaign, unused.id) is None


def test_msa_rename_moves_file_and_protects_default(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(msa_template_service, "DOCS_DIR", tmp_path)
    source = tmp_path / "MSA Custom.md"
    source.write_text("# Master Services Agreement\n\nCustom body.\n", encoding="utf-8")

    renamed = msa_template_service.rename_msa_template("MSA Custom.md", "MSA Renamed.md")

    assert renamed.filename == "MSA Renamed.md"
    assert (tmp_path / "MSA Renamed.md").exists()
    assert not source.exists()

    with pytest.raises(ValueError):
        msa_template_service.rename_msa_template(msa_template_service.DEFAULT_MSA_FILENAME, "Whatever.md")


def test_msa_preview_populates_sample_client(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(msa_template_service, "DOCS_DIR", tmp_path)
    template = (
        'This Master Services Agreement is by and between Hoyack LLC, a TEXAS LLC with offices located at '
        '118 Broadway, \\#221, San Antonio TX 78205 (“Hoyack”), and '
        '\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_, a company (“Customer”).'
    )
    (tmp_path / "MSA Sample.md").write_text(template, encoding="utf-8")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        result = preview_template("MSA Sample.md", session, client_id=None)

    assert result["is_sample"] is True
    assert result["client"] == "Sample Client, Inc."
    assert "and Sample Client, Inc." in result["content"]


def test_update_latest_proposal_draft_saves_edit_run() -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme", contact_name="Alex")
        session.add(client)
        session.commit()
        session.refresh(client)

        proposal = Proposal(client_id=client.id, title="Editable Proposal")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)

        original = ProposalDraft(
            overview_objectives="Old overview",
            issues_you_face="Issues",
            solutions_that_define_success="Solutions",
            scope_limitations=["One focused workflow."],
            pricing="Pricing",
            executive_summary="Summary",
            adversarial_estimate_notes=[],
            research_plan=[],
        )
        session.add(
            proposal_writer_service.AgentRun(
                proposal_id=proposal.id,
                agent_name="proposal_writer",
                output_json=original.model_dump_json(),
                model_used="test",
                status="completed",
            )
        )
        session.commit()

        run = proposal_writer_service.update_latest_proposal_draft(
            session,
            proposal.id,
            ProposalDraftUpdate(overview_objectives="New overview", scope_limitations=["Edited scope"]),
        )

        edited = ProposalDraft.model_validate_json(run.output_json)
        assert run.status == "edited"
        assert edited.overview_objectives == "New overview"
        assert edited.scope_limitations == ["Edited scope"]


def test_upsert_input_record_strips_nul_bytes() -> None:
    from app.api.routes.agents import _upsert_input_record

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme", contact_name="Alex")
        session.add(client)
        session.commit()
        session.refresh(client)
        proposal = Proposal(client_id=client.id, title="Acme Automation Proposal")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)

        record = _upsert_input_record(session, proposal.id, "notes\x00with\x00binary")

        assert "\x00" not in record.answer
        assert record.answer == "noteswithbinary"


def test_extract_import_text_from_docx() -> None:
    from io import BytesIO

    from app.services.import_service import extract_import_text

    buffer = BytesIO()
    doc = Document()
    doc.add_paragraph("Kickoff meeting notes")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Budget"
    table.rows[0].cells[1].text = "12000"
    doc.save(buffer)

    text = extract_import_text("notes.docx", buffer.getvalue())

    assert "Kickoff meeting notes" in text
    assert "Budget" in text
    assert "12000" in text
    assert "\x00" not in text


def test_extract_import_text_plain_text() -> None:
    from app.services.import_service import extract_import_text

    assert extract_import_text("notes.txt", b"plain notes") == "plain notes"


def test_extract_import_text_rejects_unknown_binary() -> None:
    from app.services.import_service import extract_import_text

    with pytest.raises(ValueError):
        extract_import_text("image.png", b"\x89PNG\r\n\x1a\x00binary")


def test_docx_safe_image_passes_through_native_formats(tmp_path) -> None:
    from app.services.document_service import _docx_safe_image
    png = tmp_path / "logo.png"
    png.write_bytes(b"not really a png, but the suffix is native")
    assert _docx_safe_image(png) == png


def test_docx_safe_image_converts_webp_to_png(tmp_path) -> None:
    """python-docx cannot embed WEBP; browsers can, so preview hid this."""
    from PIL import Image

    from app.services.document_service import _docx_safe_image
    webp = tmp_path / "logo.webp"
    Image.new("RGB", (10, 10), "red").save(webp, format="WEBP")
    converted = _docx_safe_image(webp)
    assert converted is not None
    assert converted.suffix == ".png"
    assert converted.exists()
    with Image.open(converted) as image:
        assert image.format == "PNG"


def test_docx_safe_image_returns_none_for_unreadable_files(tmp_path) -> None:
    from app.services.document_service import _docx_safe_image
    junk = tmp_path / "logo.webp"
    junk.write_bytes(b"this is not an image at all")
    assert _docx_safe_image(junk) is None


def test_add_picture_safely_never_raises_on_a_bad_image(tmp_path) -> None:
    """An unexportable proposal is worse than a missing logo."""
    from docx import Document as DocxDocument

    from app.services.document_service import _add_picture_safely
    junk = tmp_path / "logo.webp"
    junk.write_bytes(b"garbage")
    doc = DocxDocument()
    _add_picture_safely(doc, junk)  # must not raise


def _seeded_proposal_session(engine, *, hide_scope: bool):
    """Client + proposal + a full draft, shared by the scope-suppression tests."""
    session = Session(engine)
    client = Client(company_name="Acme", contact_name="Alex")
    session.add(client)
    session.commit()
    session.refresh(client)

    proposal = Proposal(client_id=client.id, title="Acme Automation Proposal", hide_scope_limitations=hide_scope)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)

    draft = ProposalDraft(
        overview_objectives="Overview body.",
        issues_you_face="Issues body.",
        solutions_that_define_success="Solutions body.",
        scope_limitations=["A limitation that must not be rendered when hidden."],
        pricing="| Milestone | Scope | Hours | Estimate | Notes |\n| --- | --- | ---: | ---: | --- |\n| M1 | S | 8 | $1,000 | n |",
        executive_summary="Summary body.",
        adversarial_estimate_notes=[],
    )
    proposal_writer_service._save_draft_run(
        session, proposal.id, draft, input_json={}, status="completed", model_used="test"
    )
    return session, proposal


def test_scope_limitations_rendered_by_default(monkeypatch) -> None:
    monkeypatch.setattr(proposal_writer_service, "_prepare_hermes", _no_gateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    session, proposal = _seeded_proposal_session(engine, hide_scope=False)
    with session:
        text = open(document_storage.resolve(generate_markdown(session, proposal.id, force=True).storage_key), encoding="utf-8").read()
        assert "# Scope Limitations (Phase 1)" in text
        assert "A limitation that must not be rendered when hidden." in text
        assert "- [Scope Limitations (Phase 1)](#scope-limitations-phase-1)" in text


def test_hide_scope_limitations_removes_section_and_toc_entry(monkeypatch) -> None:
    monkeypatch.setattr(proposal_writer_service, "_prepare_hermes", _no_gateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    session, proposal = _seeded_proposal_session(engine, hide_scope=True)
    with session:
        text = open(document_storage.resolve(generate_markdown(session, proposal.id, force=True).storage_key), encoding="utf-8").read()
        assert "Scope Limitations" not in text
        assert "A limitation that must not be rendered when hidden." not in text
        # Neighbouring sections and the rest of the TOC survive.
        for kept in ("# Solutions That Define Success", "# Pricing", "# Executive Summary"):
            assert kept in text

        document = generate_docx(session, proposal.id, force=True)
        doc = Document(document_storage.resolve(document.storage_key))
        body = "\n".join(p.text for p in doc.paragraphs)
        for table in doc.tables:
            for row in table.rows:
                body += "\n" + " | ".join(cell.text for cell in row.cells)
        assert "Scope Limitations" not in body
        assert "A limitation that must not be rendered when hidden." not in body
        assert "Pricing" in body and "Executive Summary" in body


def test_hide_scope_limitations_html_toc_drops_the_row(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(proposal_writer_service, "_prepare_hermes", _no_gateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    session, proposal = _seeded_proposal_session(engine, hide_scope=True)
    with session:
        markdown_path = document_storage.resolve(generate_markdown(session, proposal.id, force=True).storage_key)
    html = _markdown_to_print_html(markdown_path, toc_pages={"Pricing": 5})
    assert "Scope Limitations" not in html
    assert "Pricing" in html


def test_internal_sprint_language_is_still_stripped() -> None:
    """The 100-hour rule exists to remove Hoyack's internal sprint-window language."""
    from app.services.proposal_writer_service import _remove_internal_language

    leaked = "We will deliver the work. Hoyack can internally deliver in 100-hour sprint windows. Then we ship."
    assert "sprint" not in _remove_internal_language(leaked)
    assert "We will deliver the work." in _remove_internal_language(leaked)


def test_client_facing_100_hour_phase_survives_sanitization() -> None:
    """A real 100-hour phase is client-facing scope, not leaked internal language.

    Regression: the unconditional 100-hour pattern deleted the entire sentence, turning
    "Phase 1 is a firm 100-hour, $12,500 scope." into a dangling "Phase 1 is a firm".
    """
    from app.services.proposal_writer_service import _remove_internal_language

    real = "Phase 1 is a firm 100-hour, $12,500 scope. It begins immediately."
    assert _remove_internal_language(real) == real

    allocation = "Phase 2 is a provisional 100-hour, $12,500 allocation."
    assert _remove_internal_language(allocation) == allocation
