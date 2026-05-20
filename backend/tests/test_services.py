import json

from sqlmodel import Session, SQLModel, create_engine

from app.models import Client, PricingModel, Proposal, QARecord
from app.schemas.pricing import TAndMPricingRequest
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalDraftUpdate, ProposalWriterRequest
from docx import Document

from app.services.document_service import _markdown_to_print_html, _populate_msa_customer_fields, generate_docx, generate_markdown
from app.services.pricing_service import create_t_and_m_pricing
import app.services.proposal_writer_service as proposal_writer_service


def test_proposal_service_flow(monkeypatch) -> None:
    monkeypatch.setattr(proposal_writer_service, "get_openai_api_key", lambda: None)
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

        document = generate_markdown(session, proposal.id)
        text = open(document.storage_key, encoding="utf-8").read()
        assert document.format == "md"
        assert document.filename.endswith(".md")
        assert '<img src="../../assets/logo-light.png"' in text
        assert "Table of Contents" in text
        assert "| Milestone | Scope | Hours | Estimate | Notes |" in text
        assert "$6,000" in text
        assert "Research & Validation Tasks" not in text
        assert "Master Services Agreement" in text
        assert "IN WITNESS WHEREOF" in text


def test_markdown_uses_selected_msa_template(monkeypatch) -> None:
    monkeypatch.setattr(proposal_writer_service, "get_openai_api_key", lambda: None)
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

        document = generate_markdown(session, proposal.id)
        text = open(document.storage_key, encoding="utf-8").read()

        assert "shall remain the exclusive property of Hoyack" in text


def test_docx_cover_and_footer_follow_document_rules(monkeypatch) -> None:
    monkeypatch.setattr(proposal_writer_service, "get_openai_api_key", lambda: None)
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

        document = generate_docx(session, proposal.id)
        doc = Document(document.storage_key)
        paragraphs = [paragraph.text for paragraph in doc.paragraphs]

        assert "Prepared by: Brandon Cross" in paragraphs
        assert any("Hoyack, LLC\n118 Broadway\nSuite 221\nSan Antonio, Texas 78205" == text for text in paragraphs)
        assert doc.sections[0].different_first_page_header_footer
        footer_xml = doc.sections[0].footer._element.xml
        assert "PAGE" in footer_xml
        assert "NUMPAGES" in footer_xml
        assert any(table.cell(0, 0).text == "Document Version History" for table in doc.tables)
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
    assert "<td>Overview &amp; Objectives</td><td>4</td>" in html
    assert "<td>Pricing</td><td>8</td>" in html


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

    assert strengthened.executive_summary.startswith("Alex, thank you")
    assert "Hoyack is the right partner" in strengthened.executive_summary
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

    finalized = proposal_writer_service._finalize_client_facing_draft(draft, Client(company_name="Acme", contact_name="Alex"))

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

    finalized = proposal_writer_service._finalize_client_facing_draft(draft, Client(company_name="Acme", contact_name="Alex", billing_rate=150))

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
        proposal_id = Proposal(client_id=Client(company_name="Unused").id, title="Placeholder").id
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
