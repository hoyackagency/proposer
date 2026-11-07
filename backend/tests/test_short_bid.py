import json

import pytest

# ruff: noqa: F811 — pytest injects these imported fixtures.
import app.services.proposal_writer_service as pws
from app.models import AgentConfig, Client, Proposal, QARecord
from app.schemas.proposal_writer import ProposalWriterRequest
from tests.test_exhibits_writer import writer_draft, session, seed
from tests.test_charts_binding import fake_render
from tests.test_engagement_binding import STANDARD, standard_bound
from tests.visual_fixtures import visual_db, seed_standard


PROVISIONAL_RULE = ("- When the client directly asks for an estimate, a score, a recommendation, a choice or a split, answer it with a "
                    "provisional figure or choice and the one-line assumption it rests on ('about $X, assuming Y'). Never defer a direct "
                    "ask to a validation step; validation may refine the answer but never replaces it.")


def test_rules_answer_direct_asks_provisionally_and_plan_mode_never_replaces_an_answer() -> None:
    from app.services.variants.hoyack import render_writing_rules

    rules = render_writing_rules("Payment terms: x", "-sig")
    assert PROVISIONAL_RULE in rules
    assert ("labelled as estimates outside Hoyack's price. Client facts (budgets, deadlines, names) are never invented.") in rules
    assert rules.index(PROVISIONAL_RULE) == rules.index("- Do not invent client budgets, caps, rates, deadlines, or commitments.") + len(
        "- Do not invent client budgets, caps, rates, deadlines, or commitments.\n")
    assert ("- Research mode plan means research_plan lists concise internal validation tasks; validation refines an answer the "
            "client asked for and never replaces it.") in rules
    assert "should list concise internal validation and discovery tasks" not in rules


def test_exhibit_rule_allows_low_medium_high_and_the_third_party_estimate_exhibit() -> None:
    import app.services.proposal_writer_service as pws

    rule = pws.EXHIBITS_WRITER_RULE
    assert "A risk's likelihood and impact may be rated Low, Medium or High as a stated provisional judgement; never a numeric score." in rule
    assert "estimate (third-party, provisional)" in rule and "never invent or derive numbers" not in rule


def test_finalisation_sets_the_term_from_the_request_or_a_month_to_month_ask(session, monkeypatch) -> None:
    import app.services.proposal_writer_service as pws
    from app.schemas.proposal_writer import EngagementTerm

    base = writer_draft().model_copy(update={"pricing_model": writer_draft().pricing_model.model_copy(update={"term_months": 6})})
    asked = pws._apply_short_bid_and_term(base, ProposalWriterRequest(), discovery="Notes: six months, then month-to-month please.")
    assert asked.pricing_model.engagement_term == EngagementTerm(initial_months=6, then="month_to_month")
    explicit = EngagementTerm(initial_months=3, then="month_to_month")
    assert pws._apply_short_bid_and_term(base, ProposalWriterRequest(engagement_term=explicit), discovery="month to month").pricing_model.engagement_term == explicit
    assert pws._apply_short_bid_and_term(base, ProposalWriterRequest(), discovery="a 12-month subscription").pricing_model.engagement_term is None
    no_model = writer_draft().model_copy(update={"pricing_model": None})
    assert pws._apply_short_bid_and_term(no_model, ProposalWriterRequest(), discovery="month to month").pricing_model is None


@pytest.mark.parametrize("budget, expected", [(3000, True), (10000, True), (10001, False), (0, False), (None, False)])
def test_budget_at_or_below_the_setting_turns_short_mode_on(session, budget, expected) -> None:
    assert pws.short_bid_mode(ProposalWriterRequest(target_budget=budget), discovery="", constraints="", session=session) is expected


@pytest.mark.parametrize("text, expected", [
    ("One page if possible.", True), ("a 1-page summary", True), ("a single page", True),
    ("They won't read a long proposal.", True), ("wont read long documents", True), ("Keep it brief.", True),
    ("one of the pages", False), ("a long-term partner", False)])
def test_a_brevity_ask_turns_short_mode_on(session, text, expected) -> None:
    assert pws.short_bid_mode(ProposalWriterRequest(), discovery=text, constraints="", session=session) is expected
    assert pws.short_bid_mode(ProposalWriterRequest(), discovery="", constraints=text, session=session) is expected


def test_an_explicit_choice_wins_and_the_setting_moves_the_threshold(session, monkeypatch) -> None:
    assert pws.short_bid_mode(ProposalWriterRequest(short_bid=False, target_budget=3000), discovery="one page", constraints="", session=session) is False
    assert pws.short_bid_mode(ProposalWriterRequest(short_bid=True, target_budget=900000), discovery="", constraints="", session=session) is True
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _s, _k: {"short_bid_budget_max": 5000})
    assert pws.short_bid_mode(ProposalWriterRequest(target_budget=6000), discovery="", constraints="", session=session) is False


def test_new_installs_seed_the_threshold(db_session) -> None:
    import app.core.db as db
    from sqlmodel import select

    db._ensure_default_agent_configs()
    config = db_session.exec(select(AgentConfig).where(AgentConfig.agent_key == "proposal_writer")).first()
    assert json.loads(config.settings_json)["short_bid_budget_max"] == 10000
    assert "short_bid_budget_max" in pws.PROMPT_EXCLUDED_SETTINGS


def test_short_context_has_the_short_targets_and_no_page_fill_block(session) -> None:
    p = seed(session)
    context = pws._proposal_context(p, session.get(Client, p.client_id), [], None, ProposalWriterRequest(short_bid=True), session=session)
    for line in ("- Overview & Objectives: at most 700 characters.", "- Issues You Face: at most 700 characters.",
                 "- Solutions That Define Success: at most 1,200 characters.", "- Executive Summary: at most 900 characters.",
                 "- Pricing: the table and the payment terms only.", "- Keep the table to 2-3 rows and keep notes short."):
        assert line in context
    assert "Page-fill targets" not in context and "must fill one full page" not in context
    full = pws._proposal_context(p, session.get(Client, p.client_id), [], None, ProposalWriterRequest(), session=session)
    assert "Page-fill targets" in full and "at most 1,200 characters" not in full


def test_short_tasks_drop_full_pages_and_allow_two_to_three_milestones(session, monkeypatch) -> None:
    from types import SimpleNamespace
    from app.services import llm_tasks
    from tests.test_exhibits_writer import cost_model

    sent = []
    monkeypatch.setattr(llm_tasks, "run_sequence", lambda profile, tasks, *, timeout, prior=None: sent.extend(tasks) or {
        t.name: (cost_model() if t.name == "pricing" else writer_draft()).model_dump_json() for t in tasks})
    p = seed(session)
    pws._run_writer_tasks(p, session.get(Client, p.client_id), [], None, ProposalWriterRequest(short_bid=True), session=session)
    by_name = {t.name: t.description for t in sent}
    assert "full proposal pages" not in by_name["writer"] and "an array of 2-3 objects" in by_name["pricing"]
    sent.clear()
    pws._run_writer_tasks(p, session.get(Client, p.client_id), [], None, ProposalWriterRequest(), session=session)
    assert "full proposal pages" in {t.name: t.description for t in sent}["writer"]


def _write(session, monkeypatch, request, answer="Intake pilot.") -> tuple[dict, dict, ProposalWriterRequest]:
    seen = {}
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda proposal, client, qa, pricing, req, run_id=None, *, session, **kw:
                        seen.setdefault("request", req) and writer_draft().model_copy(update={"research_plan": ["Validate the API."]}))
    p = seed(session)
    session.add(QARecord(proposal_id=p.id, section="discovery", question_key="input", question="Input", answer=answer)); session.commit()
    run = pws.run_proposal_writer(session, p.id, request)
    return json.loads(run.input_json), json.loads(run.output_json), seen["request"]


def test_the_write_records_the_decision_and_short_mode_clears_research_and_exhibits(session, monkeypatch) -> None:
    inputs, output, sent = _write(session, monkeypatch, ProposalWriterRequest(force_llm=True, target_budget=3000, include_exhibits=True))
    assert inputs["short_bid"] is True and output["short_bid"] is True
    assert sent.short_bid is True and sent.include_exhibits is False and sent.research_mode == "off"
    assert output["research_plan"] == [] and output.get("exhibits", []) == []
    full_inputs, full_output, _ = _write(session, monkeypatch, ProposalWriterRequest(force_llm=True, target_budget=40000))
    assert full_inputs["short_bid"] is False and full_output.get("short_bid", False) is False   # B5: false on a full bid


def test_one_page_in_the_discovery_text_and_an_explicit_false(session, monkeypatch) -> None:
    inputs, output, _ = _write(session, monkeypatch, ProposalWriterRequest(force_llm=True), answer="One page if possible, please.")
    assert inputs["short_bid"] is True and output["short_bid"] is True
    inputs, output, _ = _write(session, monkeypatch, ProposalWriterRequest(force_llm=True, short_bid=False, target_budget=3000),
                               answer="One page if possible.")
    assert inputs["short_bid"] is False and output.get("short_bid", False) is False and output["research_plan"] == ["Validate the API."]


def test_glance_wanted_reads_the_switch_and_the_draft() -> None:
    import app.services.document_service as docs

    on, off = Proposal(client_id=Client().id, title="P"), Proposal(client_id=Client().id, title="P", include_glance=False)
    assert docs.glance_wanted(on, STANDARD) is True
    assert docs.glance_wanted(on, STANDARD.model_copy(update={"short_bid": True})) is False
    assert docs.glance_wanted(off, STANDARD) is False and docs.glance_wanted(on, None) is True


def test_short_mode_omits_the_glance_at_every_site(fake_render, standard_bound, tmp_path) -> None:
    import app.services.document_service as docs
    from app.services.engagement_binding import bind
    from app.services.engine_pricing import bind_standard

    s, proposal, _ = standard_bound
    short = STANDARD.model_copy(update={"short_bid": True})
    bound = bind(s, proposal, bind_standard(s, proposal, short, charts=True), charts=True)
    assert "investment" not in bound.engine_charts["images"] and bound.engagement is not None   # binding (engagement_binding.py:71)
    assert docs._glance_schedule(proposal, bound) is None and docs._glance_body(proposal, bound) is None
    assert docs.GLANCE_HEADING not in docs._toc_items(proposal, bound)
    assert docs._print_tiles(proposal, Client(company_name="C"), bound) is None
    assert docs._glance_schedule(proposal, bound, always=True) is not None   # the review packet still sees it
    text = docs._render_markdown(proposal, Client(company_name="C"), [], None, bound, tmp_path)
    assert "Engagement at a Glance" not in text and "Master Services Agreement" in text   # §12 Q2: the MSA stays attached


def test_short_mode_keeps_a_matching_experience_entry(tmp_path) -> None:
    import app.services.document_service as docs
    from app.schemas.proposal_writer import RelevantExperience

    proposal = Proposal(client_id=Client().id, title="P", msa_template="none")
    short = STANDARD.model_copy(update={"short_bid": True,
                                        "relevant_experience": [RelevantExperience(id="pos", title="POS sync", text="Fixed a POS sync.")]})
    assert "# Relevant Experience" in docs._render_markdown(proposal, Client(company_name="C"), [], None, short, tmp_path)
    empty = short.model_copy(update={"relevant_experience": []})
    assert "Relevant Experience" not in docs._render_markdown(proposal, Client(company_name="C"), [], None, empty, tmp_path)


def test_the_export_passes_short_bid_to_the_layout_pass(fake_render, standard_bound, monkeypatch) -> None:
    import app.services.document_service as docs
    from pypdf import PdfWriter

    s, proposal, tmp_path = standard_bound
    run = pws._latest_writer_run(s, proposal.id)
    run.output_json = json.dumps({**json.loads(run.output_json), "short_bid": True}); s.add(run); s.commit()
    seen = {}
    real_pass = docs.run_layout_pass
    monkeypatch.setattr(docs, "run_layout_pass", lambda render, **kw: seen.update(short_bid=kw.get("short_bid")) or real_pass(render, **kw))

    def blank_pdf(html_path, pdf_path) -> None:   # as tests/layout/test_layout_pass_with_kit.py:100-105
        writer = PdfWriter()
        writer.add_blank_page(612, 792)
        with open(pdf_path, "wb") as handle:
            writer.write(handle)

    monkeypatch.setattr(docs, "_render_html_to_pdf", blank_pdf)
    docs.generate_pdf(s, proposal.id, force=True, output_dir=tmp_path / "pdf", persist=False)
    assert seen["short_bid"] is True


@pytest.mark.parametrize("text", ["month to month", "month-to-month"])
def test_term_from_constraints_and_short_decision_survive_deterministic_fallback(session, monkeypatch, text):
    from app.schemas.proposal_writer import EngagementTerm

    def offline(*args, **kwargs):
        raise RuntimeError("synthetic offline gateway")

    monkeypatch.setattr(pws, "_run_writer_tasks", offline)
    run = pws.run_proposal_writer(session, seed(session).id, ProposalWriterRequest(
        target_budget=3000, adversarial_constraints=text, include_exhibits=True))
    assert run.status == "fallback"
    inputs, output = json.loads(run.input_json), json.loads(run.output_json)
    assert inputs["short_bid"] is output["short_bid"] is True
    assert output["pricing_model"]["engagement_term"] == EngagementTerm().model_dump()
    assert output["research_plan"] == [] and output.get("exhibits", []) == []


@pytest.mark.parametrize("short", [True, False])
def test_pricing_regeneration_keeps_the_term_and_recorded_short_choice(session, monkeypatch, short):
    from app.schemas.proposal_writer import EngagementTerm, ProposalSectionRegenerateRequest

    term = EngagementTerm(initial_months=3)
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *args, **kwargs: writer_draft())
    proposal = seed(session)
    original = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(
        force_llm=True, short_bid=short, target_budget=3000, engagement_term=term))
    assert json.loads(original.input_json)["short_bid"] is short
    monkeypatch.setattr(pws, "_run_pricing_modeler", lambda *args, **kwargs: writer_draft().pricing_model)
    for _ in range(2):
        run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing"))
        draft = pws.ProposalDraft.model_validate_json(run.output_json)
        recovered = pws._writer_request_from_run(run)
        assert draft.pricing_model.engagement_term == term
        assert draft.short_bid is short and recovered.short_bid is short
        assert recovered.engagement_term == term


def test_planning_context_uses_short_targets_with_short_request(session):
    proposal = seed(session)
    context = pws._proposal_context(proposal, session.get(Client, proposal.client_id), [], None,
                                    ProposalWriterRequest(engagement_kind="greenfield", short_bid=True), session=session)
    assert "Short-bid targets" in context and "Page-fill targets" not in context
    assert "Start with a grateful thank-you" not in context
    assert "Ongoing support: offered" not in context


def _capture_writer_prompt(session, monkeypatch, proposal, request):
    from app.services import llm_tasks
    from tests.test_exhibits_writer import cost_model

    sent = []
    monkeypatch.setattr(llm_tasks, "run_sequence", lambda profile, tasks, *, timeout, prior=None: sent.extend(tasks) or {
        t.name: (cost_model() if t.name == "pricing" else writer_draft()).model_dump_json() for t in tasks})
    pws._run_writer_tasks(proposal, session.get(Client, proposal.client_id), [], None, request, session=session)
    return {task.name: task.description for task in sent}["writer"]


def test_short_voice_uses_notes_then_id_with_separate_sha256_bytes(session):
    from hashlib import sha256

    proposal = seed(session)
    proposal.notes = "job-notes-alpha"
    voice = pws._short_bid_voice(proposal)
    digest = sha256(proposal.notes.encode("utf-8")).digest()
    assert voice.structure == pws.SHORT_BID_VOICE_STRUCTURES[digest[0] % len(pws.SHORT_BID_VOICE_STRUCTURES)]
    assert voice.cta == pws.SHORT_BID_CTAS[digest[1] % len(pws.SHORT_BID_CTAS)]
    assert voice == pws._short_bid_voice(proposal)

    proposal.notes = None
    by_id = pws._short_bid_voice(proposal)
    digest = sha256(str(proposal.id).encode("utf-8")).digest()
    assert by_id.structure == pws.SHORT_BID_VOICE_STRUCTURES[digest[0] % len(pws.SHORT_BID_VOICE_STRUCTURES)]
    assert by_id.cta == pws.SHORT_BID_CTAS[digest[1] % len(pws.SHORT_BID_CTAS)]


def test_short_prompt_rotates_structure_and_cta_across_identities_and_retries(session, monkeypatch):
    identities = ["intake-alpha", "reporting-beta", "sage-gamma", "quickbooks-delta", "workflow-epsilon", "api-zeta"]
    prompts = {}
    for identity in identities:
        proposal = seed(session)
        proposal.notes = identity
        session.add(proposal)
        session.commit()
        prompt = _capture_writer_prompt(session, monkeypatch, proposal, ProposalWriterRequest(short_bid=True))
        voice = pws._short_bid_voice(proposal)
        assert voice.structure in prompt and voice.cta in prompt
        assert prompt == _capture_writer_prompt(session, monkeypatch, proposal, ProposalWriterRequest(short_bid=True))
        assert "2-4 sentences" in prompt and "roughly 50-90 words" in prompt
        assert "one or two short paragraphs" in prompt
        assert "evidence-backed confidence" in prompt and "one real pitfall" in prompt
        assert "sharp, observant friend" in prompt and "everyday analogy" in prompt
        assert "Never mention price, fee, rate, budget or hours" in prompt
        assert "I am available to start immediately" in prompt
        assert "at most two restrained component hints" in prompt
        assert "detailed proposal" in prompt
        assert "The executive_summary is the hype section" not in prompt
        assert "Start with a grateful thank-you" not in prompt
        assert "full proposal pages" not in prompt
        prompts[identity] = prompt

    assert len({pws._short_bid_voice(Proposal(client_id=Client().id, title="P", notes=identity)).structure
                for identity in identities}) > 1
    assert len({pws._short_bid_voice(Proposal(client_id=Client().id, title="P", notes=identity)).cta
                for identity in identities}) > 1
    normal = _capture_writer_prompt(session, monkeypatch, proposal, ProposalWriterRequest(short_bid=False))
    assert "The executive_summary is the hype section" in normal
    assert "full proposal pages" in normal


def _concise_summary():
    return (
        "The intake flow has a solid first workflow, and the exception paths are where these projects usually wander off into the weeds. "
        "We’ll map those boundaries before building, with acceptance checks that prove the happy path and the oddball cases behave. "
        "Want to set up a quick video intro, or would you rather I send the detailed proposal?"
    )


def test_short_upwork_finalization_preserves_natural_voice_and_cta_without_commercial_padding(session):
    proposal = seed(session)
    proposal.upwork_safe = True
    summary = _concise_summary()
    draft = writer_draft().model_copy(update={"executive_summary": summary})
    finalized = pws._strengthen_executive_summary(
        draft, session.get(Client, proposal.client_id), request=ProposalWriterRequest(short_bid=True), proposal=proposal,
    )
    assert finalized.executive_summary == summary
    for forbidden in ("$", "rate", "hour", "availability", "thank", "right partner", "approve", "calendly", "repository"):
        assert forbidden not in finalized.executive_summary.lower()
    assert finalized.executive_summary.endswith("Want to set up a quick video intro, or would you rather I send the detailed proposal?")


def test_short_upwork_finalization_does_not_invent_missing_price_or_cta(session):
    proposal = seed(session)
    proposal.upwork_safe = True
    summary = "The supplied intake evidence supports a careful first workflow with human review."
    draft = writer_draft().model_copy(update={"executive_summary": summary})
    finalized = pws._strengthen_executive_summary(
        draft, session.get(Client, proposal.client_id), request=ProposalWriterRequest(short_bid=True), proposal=proposal,
    )
    assert finalized.executive_summary == summary
    assert "$" not in finalized.executive_summary and "Would you like" not in finalized.executive_summary


def test_short_non_upwork_summary_keeps_the_required_signature(session):
    proposal = seed(session)
    summary = _concise_summary()
    draft = writer_draft().model_copy(update={"executive_summary": summary})
    finalized = pws._strengthen_executive_summary(
        draft, session.get(Client, proposal.client_id), request=ProposalWriterRequest(short_bid=True), proposal=proposal,
    )
    assert finalized.executive_summary == f"{summary}\n\n{pws.EXECUTIVE_SIGNATURE_BLOCK}"


def test_short_request_recovery_and_summary_regeneration_keep_voice_without_padding(session, monkeypatch):
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest

    proposal = seed(session)
    proposal.upwork_safe = True
    proposal.notes = "stable-regeneration-job"
    session.add(proposal)
    session.commit()
    seen = []
    summary = _concise_summary()

    def fake_writer(proposal, client, qa, pricing, request, run_id=None, *, session, **kwargs):
        seen.append(request)
        return writer_draft().model_copy(update={"executive_summary": summary})

    monkeypatch.setattr(pws, "_run_writer_tasks", fake_writer)
    original = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(force_llm=True, short_bid=True))
    assert json.loads(original.output_json)["executive_summary"] == summary
    assert pws._writer_request_from_run(original).short_bid is True

    regenerated = pws.regenerate_proposal_section(
        session, proposal.id, ProposalSectionRegenerateRequest(section_key="executive_summary"),
    )
    assert json.loads(regenerated.output_json)["executive_summary"] == summary
    assert json.loads(regenerated.input_json)["short_bid"] is True
    assert pws._writer_request_from_run(regenerated).short_bid is True
    assert all(request.short_bid is True for request in seen)


@pytest.mark.parametrize("signed", [False, True])
def test_master_revision_restores_the_exact_upwork_summary_cta(signed):
    from app.schemas.adversarial import MasterRevision
    from app.services.adversarial import revision as revision_module

    cta = pws.SHORT_BID_CTAS[0]
    signature = f"\n\n{pws.EXECUTIVE_SIGNATURE_BLOCK}" if signed else ""
    original = f"Evidence supports the plan and the exception paths have acceptance checks. {cta}{signature}"
    raw = writer_draft().model_copy(
        update={"executive_summary": original, "short_upwork_summary": True}
    ).model_dump(mode="json")
    prepared = revision_module.RevisionInput(
        panel_id="p",
        base_run_id="b",
        origin_run_id="b",
        template="planning",
        raw=raw,
        request=ProposalWriterRequest(short_upwork_summary=True),
        model_used="test-writer",
        prompt="prompt",
        findings=[],
        allowed=sorted(revision_module.DEFAULT_FIELDS),
    )
    candidate = {**raw, "executive_summary": f"Revised planning summary.{signature}"}
    screened = revision_module.Screened(
        revision=MasterRevision(summary="Removed the CTA"),
        candidate=candidate,
        applied=[{"section": "executive_summary", "cluster_keys": []}],
        dropped=[],
    )
    result = revision_module.conclude(prepared, screened, None, None)
    assert result.candidate["executive_summary"].endswith(f"{cta}{signature}")


def test_upwork_summary_keeps_the_full_document_context(session):
    proposal = seed(session)
    context = pws._proposal_context(
        proposal,
        session.get(Client, proposal.client_id),
        [],
        None,
        ProposalWriterRequest(short_upwork_summary=True),
        session=session,
    )
    assert "Page-fill targets" in context
    assert "at most 1,200 characters" not in context


def test_upwork_summary_keeps_full_tasks_research_and_exhibits(session, monkeypatch):
    from app.services import llm_tasks
    from tests.test_exhibits_writer import cost_model

    sent = []
    monkeypatch.setattr(
        llm_tasks,
        "run_sequence",
        lambda profile, tasks, *, timeout, prior=None: sent.extend(tasks) or {
            task.name: (cost_model() if task.name == "pricing" else writer_draft()).model_dump_json()
            for task in tasks
        },
    )
    proposal = seed(session)
    pws._run_writer_tasks(
        proposal,
        session.get(Client, proposal.client_id),
        [],
        None,
        ProposalWriterRequest(short_upwork_summary=True),
        session=session,
    )
    prompts = {task.name: task.description for task in sent}
    assert "full proposal pages" in prompts["writer"]
    assert "an array of 2-5 objects" in prompts["pricing"]
    assert "Short-bid executive_summary requirements" in prompts["writer"]

    inputs, output, request = _write(
        session,
        monkeypatch,
        ProposalWriterRequest(
            force_llm=True,
            target_budget=7000,
            include_exhibits=True,
            short_upwork_summary=True,
        ),
    )
    assert inputs["short_upwork_summary"] is True
    assert inputs["short_bid"] is False
    assert output["short_upwork_summary"] is True
    assert output.get("short_bid", False) is False
    assert output["research_plan"] == ["Validate the API."]
    assert request.include_exhibits is True
    assert request.research_mode != "off"


@pytest.mark.parametrize(
    "summary",
    [
        "The exact rate is $150/hour. Would you like the detailed proposal?",
        "The planning phase is $15,000. Would you like the detailed proposal?",
    ],
)
def test_upwork_summary_guard_rejects_a_dollar_amount(session, summary):
    proposal = seed(session)
    proposal.upwork_safe = True
    draft = writer_draft().model_copy(update={"executive_summary": summary})
    error = pws._upwork_summary_review(
        draft, ProposalWriterRequest(short_upwork_summary=True)
    )
    assert error is not None and "must not carry a dollar amount" in error


def test_short_summary_instruction_asks_for_first_person_and_no_task_walkthrough(session):
    proposal = seed(session)
    instruction = pws.short_bid_summary_instruction(proposal)
    assert "first person singular (I, me, my), never we, us or our" in instruction
    assert "Say directly that I can do this work" in instruction
    assert "task-by-task walkthrough" in instruction


def test_first_person_voice_rule_names_the_rule_every_writer_pass_shares():
    from app.services.adversarial import revision

    assert "first person singular" in pws.FIRST_PERSON_VOICE_RULE
    assert "Never narrate as we, us, our" in pws.FIRST_PERSON_VOICE_RULE
    assert "first person singular: I, me, my; never we, us or our" in revision.EDIT_RULES


@pytest.mark.parametrize(
    "summary",
    [
        "Please identify the available data sources and current systems through Upwork. Would you like the detailed proposal?",
        "Share representative Excel tabs and the available research references. Would you like the detailed proposal?",
        "I can start immediately and keep a steady schedule once the capacity question is settled. Would you like the detailed proposal?",
        "My rate is competitive for this scope and the cost of errors is high. Would you like the detailed proposal?",
        "We can start with 15 hours per week and a weekly budget review. Would you like the detailed proposal?",
    ],
)
def test_upwork_summary_guard_accepts_everything_but_a_dollar_amount(session, summary):
    proposal = seed(session)
    proposal.upwork_safe = True
    draft = writer_draft().model_copy(update={"executive_summary": summary})
    assert pws._upwork_summary_review(draft, ProposalWriterRequest(short_upwork_summary=True)) is None
