import json

from app.schemas.company_profile import CompanyProfile, ExperienceEntry
from app.schemas.proposal_writer import ProposalDraft
from app.services import experience as xp
from app.services.company_profile import DEFAULT_PROFILE


def draft(ids) -> ProposalDraft:
    return ProposalDraft(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=[], pricing="p",
                         executive_summary="e", adversarial_estimate_notes=[], relevant_experience_ids=ids)


def entry(i, **kw) -> ExperienceEntry:
    base = dict(id=i, title=i.title(), client_type="a utility", summary=f"Worked for a utility on {i}.")
    base.update(kw)
    return ExperienceEntry(**base)


PROFILE = CompanyProfile(past_performance=[entry("a"), entry("b"), entry("c"), entry("d"), entry("e"), entry("off", active=False)])


def ids(d) -> list[str]:
    return [item.id for item in d.relevant_experience]


def test_writer_ids_kept_in_order_unknown_and_inactive_ignored() -> None:
    result = xp.apply_experience(draft(["c", "zzz", "off", "a"]), PROFILE, {})
    assert ids(result) == ["c", "a"] and result.relevant_experience_ids == []


def test_pins_first_never_dropped_excludes_never_shown_and_cap() -> None:
    result = xp.apply_experience(draft(["a", "b", "c", "d", "e"]), PROFILE, {"pinned": ["e"], "excluded": ["b"]})
    assert ids(result) == ["e", "a", "c", "d"]
    many = xp.apply_experience(draft([]), PROFILE, {"pinned": ["a", "b", "c", "d", "e"]})
    assert ids(many) == ["a", "b", "c", "d", "e"]


def test_text_is_anonymous_unless_naming_is_allowed() -> None:
    profile = CompanyProfile(past_performance=[entry("x", client_name="Acme Power", outcomes=["Cut close time 40%"]), entry("y", client_name="Beta Grid", may_name_client=True)])
    result = xp.apply_experience(draft(["x", "y"]), profile, {})
    x, y = result.relevant_experience
    assert "Acme" not in x.text and "a utility" in x.text and "Cut close time 40%" in x.text
    assert y.text.startswith("For Beta Grid:")


def test_prompt_blocks_list_policies_and_active_non_excluded_entries() -> None:
    block = xp.prompt_block(PROFILE.model_copy(update={"policies": ["No warranty."]}), {"pinned": ["a"], "excluded": ["b"]})
    assert "No warranty." in block and "- a: A" in block and "- b:" not in block and "- off:" not in block
    assert "Pinned (always included): a" in block


def test_empty_experience_is_left_out_of_serialized_drafts() -> None:
    dumped = json.loads(draft([]).model_dump_json())
    assert "relevant_experience" not in dumped and "relevant_experience_ids" not in dumped


def test_default_profile_entries_render_without_names() -> None:
    result = xp.apply_experience(draft(["pharma-dea-automation"]), DEFAULT_PROFILE, {})
    assert result.relevant_experience[0].text.startswith("Built automation that moves DEA")


import pytest
from sqlmodel import Session, SQLModel, create_engine

import app.services.proposal_writer_service as pws
from app.models import Client, Proposal, QARecord
from app.schemas.proposal_writer import ProposalWriterRequest


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {"hermes_profile": "proposal-writer", "default_weekly_hours": 15})
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _r, role="writer", **_: {"provider": "hermes", "hermes_profile": "test-profile", "model_name": "test-profile", "model_string": "openai/hermes-agent", "base_url": "http://gateway.test:8643/p/test-profile/v1", "api_key": "test-hermes-key", "timeout": 900.0, "model_used": "hermes/test-profile"})
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def seed(s, **kw) -> Proposal:
    c = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
    s.add(c); s.commit()
    p = Proposal(client_id=c.id, title="Pilot", **kw)
    s.add(p); s.commit()
    s.add(QARecord(proposal_id=p.id, section="discovery", question_key="meeting_notes", question="Notes", answer="Sage intake pilot."))
    s.commit()
    return p


def test_writer_run_renders_selected_and_pinned_experience(session, monkeypatch) -> None:
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: draft(["sage-expertise", "made-up"]))
    p = seed(session, experience_json='{"pinned": ["fintech-platform"]}')
    output = json.loads(pws.run_proposal_writer(session, p.id, ProposalWriterRequest(force_llm=True)).output_json)
    assert [e["id"] for e in output["relevant_experience"]] == ["fintech-platform", "sage-expertise"]
    assert "relevant_experience_ids" not in output


def test_context_carries_policies_and_library(session) -> None:
    p = seed(session, experience_json='{"excluded": ["sage-expertise"]}')
    context = pws._proposal_context(p, session.get(Client, p.client_id), [], None, ProposalWriterRequest(), session=session)
    assert "Hoyack policies" in context and "pharma-dea-automation" in context and "- sage-expertise:" not in context
    assert "experience_json" not in context


def _render_env(tmp_path, monkeypatch):
    import app.services.document_service as docs

    monkeypatch.setattr(docs, "get_settings", lambda: type("S", (), {"generated_documents_dir": str(tmp_path)})())
    return docs


def rendered_draft(entries) -> ProposalDraft:
    from app.schemas.proposal_writer import RelevantExperience

    return ProposalDraft(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=["x"], pricing="p",
                         executive_summary="e", adversarial_estimate_notes=[], relevant_experience=[RelevantExperience(**e) for e in entries])


def test_markdown_section_sits_between_solutions_and_scope_with_toc(tmp_path, monkeypatch) -> None:
    docs = _render_env(tmp_path, monkeypatch)
    proposal = Proposal(client_id=Client().id, title="P", msa_template="none")
    text = docs._render_markdown(proposal, Client(company_name="C"), [], None, rendered_draft([{"id": "a", "title": "Sage expertise", "text": "Since the 1990s."}]), tmp_path)
    assert text.index("# Solutions That Define Success") < text.index("# Relevant Experience") < text.index("# Scope Limitations")
    assert "- **Sage expertise**: Since the 1990s." in text and "- [Relevant Experience](#relevant-experience)" in text
    empty = docs._render_markdown(proposal, Client(company_name="C"), [], None, rendered_draft([]), tmp_path)
    assert "Relevant Experience" not in empty


def test_docx_renders_experience_bullets(session, tmp_path, monkeypatch) -> None:
    from docx import Document as DocxDocument

    docs = _render_env(tmp_path, monkeypatch)
    p = seed(session, msa_template="none")
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda _s, _pid: rendered_draft([{"id": "a", "title": "Sage expertise", "text": "Since the 1990s."}]))
    paragraphs = [x.text for x in DocxDocument(tmp_path / docs.generate_docx(session, p.id).storage_key).paragraphs]
    assert any(text.endswith("\tRelevant Experience") for text in paragraphs) and "Sage expertise: Since the 1990s." in paragraphs


def test_update_draft_edits_relevant_experience(session, monkeypatch) -> None:
    from app.schemas.proposal_writer import ProposalDraftUpdate, RelevantExperience

    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: draft(["sage-expertise"]))
    p = seed(session)
    pws.run_proposal_writer(session, p.id, ProposalWriterRequest(force_llm=True))
    pws.update_latest_proposal_draft(session, p.id, ProposalDraftUpdate(relevant_experience=[RelevantExperience(id="custom", title="Custom", text="Edited.")]))
    output = json.loads(pws._latest_writer_run(session, p.id).output_json)
    assert output["relevant_experience"] == [{"id": "custom", "title": "Custom", "text": "Edited."}]


def test_regenerating_pricing_keeps_structured_payment_terms(session, monkeypatch) -> None:
    from app.schemas.proposal_writer import PricingCostModel, ProposalDraftUpdate, ProposalSectionRegenerateRequest

    model = PricingCostModel(billing_rate=150, total_hours=10, total_budget=1500, milestones=[dict(milestone="M1", scope="s", hours=10, estimate=1500, tasks=[dict(task="t", hours=10)])])
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: draft([]).model_copy(update={"pricing_model": model}))
    monkeypatch.setattr(pws, "_run_pricing_modeler", lambda *a, **k: model)
    p = seed(session, payment_terms_json='{"type": "upwork_escrow", "advance_percent": 20, "review_days": 5}', upwork_safe=True)
    pws.run_proposal_writer(session, p.id, ProposalWriterRequest(force_llm=True))
    pws.update_latest_proposal_draft(session, p.id, ProposalDraftUpdate(issues_you_face="Edited."))
    pws.regenerate_proposal_section(session, p.id, ProposalSectionRegenerateRequest(section_key="pricing"))
    pricing = json.loads(pws._latest_writer_run(session, p.id).output_json)["pricing"]
    assert "paid through Upwork as an advance" in pricing and "invoice 20% of the approved project budget" not in pricing


def test_upwork_safe_coerces_invoice_terms_to_upwork_terms_by_method(session) -> None:
    p = seed(session, payment_terms_json='{"type": "net", "advance_percent": 20, "net_days": 30}', upwork_safe=True)
    terms = pws._resolve_payment_terms(ProposalWriterRequest(), p)  # auto pricing is time and materials
    assert terms.type == "upwork_hourly" and terms.advance_percent == 0
    terms = pws._resolve_payment_terms(ProposalWriterRequest(pricing_method="fixed_price"), p)
    assert terms.type == "upwork_escrow" and terms.advance_percent == 20


def test_planning_and_thunderstaff_contexts_have_no_experience_block(session) -> None:
    p = seed(session)
    context = pws._proposal_context(p, session.get(Client, p.client_id), [], None, ProposalWriterRequest(engagement_kind="greenfield"), session=session)
    assert "Past performance library" not in context


def test_named_entries_prefix_the_client_name() -> None:
    profile = CompanyProfile(past_performance=[entry("y", client_name="Beta Grid", may_name_client=True, summary="Built a grid tool.")])
    assert xp.apply_experience(draft(["y"]), profile, {}).relevant_experience[0].text.startswith("For Beta Grid: Built a grid tool.")


def test_prompt_asks_for_zero_to_four_fitting_ids_and_lists_tags_and_client_type() -> None:
    profile = CompanyProfile(past_performance=[entry("a", tags=["erp", "inventory"], client_type="a bike shop")])
    block = xp.prompt_block(profile, {})
    assert ("Return relevant_experience_ids: 0-4 ids, only entries whose work matches this client's industry or the proposed "
            "scope; an empty array is correct when none fit.") in block
    assert "the 2-4 ids most relevant" not in block
    assert "- a: A: Worked for a utility on a. (client type: a bike shop; tags: erp, inventory)" in block
    assert "(client type: a utility; tags: none)" in xp.prompt_block(PROFILE, {})


def test_no_fitting_entry_and_no_pin_gives_no_section() -> None:
    assert xp.apply_experience(draft([]), PROFILE, {}).relevant_experience == []
    assert [e.id for e in xp.apply_experience(draft([]), PROFILE, {"pinned": ["b"]}).relevant_experience] == ["b"]  # pins stay


def test_facts_follow_the_rules_under_a_non_overriding_heading() -> None:
    profile = PROFILE.model_copy(update={"policies": ["No warranty."], "facts": ["ISO 27001 certified since 2021.", "Team of 12 engineers."]})
    block = xp.prompt_block(profile, {})
    assert xp.FACTS_HEADING in block
    rules_at, facts_at = block.index(xp.RULES_HEADING), block.index(xp.FACTS_HEADING)
    assert rules_at < facts_at
    assert block.index("- ISO 27001 certified since 2021.") > facts_at and block.index("- Team of 12 engineers.") > facts_at
    assert "never override" in xp.FACTS_HEADING
    assert "Hoyack" not in block


def test_no_facts_means_no_facts_heading() -> None:
    block = xp.prompt_block(PROFILE, {})
    assert xp.FACTS_HEADING not in block and "Hoyack" not in block


def test_the_rules_heading_is_neutral_and_keeps_its_priority() -> None:
    heading = xp.RULES_HEADING
    assert "always follow" in heading and "override" in heading and "Hoyack" not in heading
    block = xp.prompt_block(PROFILE.model_copy(update={"policies": ["No warranty."]}), {})
    assert block.startswith(heading) and "- No warranty." in block
    assert "the app renders" in block.lower()
