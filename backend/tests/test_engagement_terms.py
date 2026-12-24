import json
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine

import app.services.proposal_writer_service as pws
from app.models import Client, Proposal, QARecord
from app.schemas.company_profile import CompanyProfile
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalWriterRequest
from app.services.commercial import hourly_terms_sentence
from app.services.engagement import LEGACY_TERMS_SENTENCES, resolve_schedule_terms, terms_from_pricing_text
from app.services.proposal_writer_service import _escrow_text, _structured_payment_terms
from tests.settings_fixtures import HOYACK_SETTINGS

HOURLY_SENTENCE = hourly_terms_sentence(HOYACK_SETTINGS.commercial)  # the organization's hourly terms at the seed

TYPES = ("deposit_monthly", "net", "substantial_completion", "upwork_escrow")


def normalised(terms: PaymentTerms) -> PaymentTerms:
    if terms.type in ("net", "substantial_completion"):
        return terms.model_copy(update={"net_days": terms.net_days or 30})
    if terms.type == "upwork_escrow":
        return terms.model_copy(update={"net_days": None})
    return terms


@pytest.mark.parametrize("terms", [PaymentTerms(type=t, advance_percent=a, review_days=r, net_days=n)
                                   for t in TYPES for a in (0, 20, 25) for r in (None, 5) for n in (None, 15)])
def test_round_trip(terms):
    got = terms_from_pricing_text("| x |\n\n" + _structured_payment_terms(terms) + "\n\nAdditional work is billed at the rate.")
    assert got == normalised(terms)


def test_default_sentence():
    assert terms_from_pricing_text(LEGACY_TERMS_SENTENCES[0]) == PaymentTerms(type="deposit_monthly", advance_percent=20)


def test_free_text_variants():
    assert terms_from_pricing_text(
        "Payment terms: Hoyack will not invoice a project deposit for this engagement. Hoyack will invoice upon substantial "
        "completion, with payment due 45 days after substantial completion.") == PaymentTerms(
        type="substantial_completion", advance_percent=0, net_days=45)
    assert terms_from_pricing_text(_escrow_text(30, "escrow")) == PaymentTerms(type="upwork_escrow", advance_percent=30)


@pytest.mark.parametrize("text", ["We bill as we go.", "", "Payment terms: pay us whenever.",
                                  "Payment terms: Hoyack will not invoice a project deposit for this engagement. Remaining payment timing will follow the approved proposal terms."])
def test_none_on_reworded_sentence(text):
    assert terms_from_pricing_text(text) is None


PROFILE = CompanyProfile()


def proposal_ns(terms=None, upwork_safe=False):
    # No defaults snapshot: the payment-terms chain falls back to the profile default, as it does today.
    return SimpleNamespace(id=None, payment_terms=terms, upwork_safe=upwork_safe, defaults=None)


def test_chain_prefers_stored():
    stored = {"type": "net", "advance_percent": 10, "net_days": 45}
    got = resolve_schedule_terms(proposal_ns(stored), PROFILE, SimpleNamespace(pricing=_structured_payment_terms(PaymentTerms(type="substantial_completion"))))
    assert got == PaymentTerms(type="net", advance_percent=10, net_days=45)


def test_chain_falls_back_to_text_then_none():
    draft = SimpleNamespace(pricing=LEGACY_TERMS_SENTENCES[0])
    assert resolve_schedule_terms(proposal_ns(), PROFILE, draft) == PaymentTerms(type="deposit_monthly", advance_percent=20)
    assert resolve_schedule_terms(proposal_ns(), PROFILE, SimpleNamespace(pricing="nothing here")) is None


def test_chain_upwork_safe_escrow_text():
    draft = SimpleNamespace(pricing=_escrow_text(20, "Upwork escrow"))
    got = resolve_schedule_terms(proposal_ns(upwork_safe=True), PROFILE, draft)
    assert got is not None and got.type == "upwork_escrow" and got.advance_percent == 20


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {"hermes_profile": "proposal-writer", "default_weekly_hours": 15})
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request, role="writer", **_: {
        "provider": "hermes", "hermes_profile": "t", "model_name": "t", "model_string": "openai/hermes-agent",
        "base_url": "http://gateway.test:8643/p/t/v1", "api_key": "k", "timeout": 900.0, "model_used": "hermes/t"})
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


def seed(session, terms_json=None) -> Proposal:
    client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Pilot", payment_terms_json=terms_json)
    session.add(proposal)
    session.commit()
    session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="meeting_notes", question="Notes", answer="Intake pilot."))
    session.commit()
    return proposal


def write(session, monkeypatch, proposal, request):
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=20, total_hours=20, total_budget=3000,
                             milestones=[dict(milestone="M1", scope="Pilot", hours=20, estimate=3000)])
    draft = ProposalDraft(overview_objectives="Plan.", issues_you_face="Manual.", solutions_that_define_success="Automate.",
                          scope_limitations=["Hosting excluded."], pricing="Rendered.", pricing_model=model, adversarial_estimate_notes=[], research_plan=[],
                          executive_summary="Pat, thank you. Hoyack is the right partner. The next step is to approve this proposal.")
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: draft)
    run = pws.run_proposal_writer(session, proposal.id, request)
    assert run.status == "completed"
    session.refresh(proposal)
    return run


def test_writer_stores_rendered_terms(session, monkeypatch):
    proposal = seed(session)
    terms = PaymentTerms(type="net", advance_percent=10, net_days=45)
    write(session, monkeypatch, proposal, ProposalWriterRequest(force_llm=True, payment_terms=terms))
    assert proposal.payment_terms == terms.model_dump()


def test_writer_keeps_existing_terms(session, monkeypatch):
    existing = {"type": "substantial_completion", "advance_percent": 0, "review_days": None, "net_days": 60}
    proposal = seed(session, json.dumps(existing))
    write(session, monkeypatch, proposal, ProposalWriterRequest(force_llm=True))
    assert proposal.payment_terms == existing


# WS12 final fix 3: only terms the request itself carried are stored; the Upwork-safe override and the company default
# stay derived.
DEFAULT_TERMS = PaymentTerms(type="net", advance_percent=10, net_days=30)


def _with_default(monkeypatch, terms):
    import app.services.company_profile as company_profile

    monkeypatch.setattr(company_profile, "get_profile", lambda _session, _organization_id=None: CompanyProfile(default_payment_terms=terms))


@pytest.mark.parametrize("default", [None, DEFAULT_TERMS])
def test_writer_never_stores_upwork_override(session, monkeypatch, default):
    _with_default(monkeypatch, default)
    proposal = seed(session)
    proposal.upwork_safe = True
    session.add(proposal); session.commit()
    write(session, monkeypatch, proposal, ProposalWriterRequest(force_llm=True))
    assert proposal.payment_terms_json is None


def test_writer_never_stores_profile_default(session, monkeypatch):
    _with_default(monkeypatch, DEFAULT_TERMS)
    proposal = seed(session)
    write(session, monkeypatch, proposal, ProposalWriterRequest(force_llm=True))
    assert proposal.payment_terms_json is None


def test_writer_stores_request_terms_as_given_on_upwork_safe(session, monkeypatch):
    _with_default(monkeypatch, DEFAULT_TERMS)
    proposal = seed(session)
    proposal.upwork_safe = True
    session.add(proposal); session.commit()
    terms = PaymentTerms(type="net", advance_percent=10, net_days=45)
    write(session, monkeypatch, proposal, ProposalWriterRequest(force_llm=True, payment_terms=terms))
    assert proposal.payment_terms == terms.model_dump()


@pytest.mark.parametrize("terms", [
    PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=22750, term_months=6),
    PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=11375.5, term_months=1, review_days=5),
    PaymentTerms(type="deposit_monthly", advance_percent=20, monthly_ceiling=11400),
    PaymentTerms(type="deposit_monthly", advance_percent=10, net_days=45, monthly_ceiling=22800),
    PaymentTerms(type="net", advance_percent=20, net_days=30),
    PaymentTerms(type="net", advance_percent=0, net_days=30),
])
def test_rc3_sentences_round_trip(terms):
    text = _structured_payment_terms(terms)
    assert terms_from_pricing_text("| x |\n\n" + text + "\n\nAdditional work is billed at the rate.") == terms


def test_method_sentences_verbatim():
    assert _structured_payment_terms(PaymentTerms(type="net", advance_percent=0, net_days=30)) == (
        "Payment terms: Hoyack will invoice on acceptance of each milestone, with payment due 30 days after invoice.")
    assert _structured_payment_terms(PaymentTerms(type="net", advance_percent=20, net_days=30)) == (
        "Payment terms: Hoyack will invoice 20% of the approved project budget up front as a project deposit, credited against "
        "the milestone acceptance invoices. Hoyack will invoice on acceptance of each milestone, with payment due 30 days after invoice.")
    assert _structured_payment_terms(PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=22750,
                                                  term_months=6)) == (
        "Payment terms: Hoyack will invoice a flat monthly fee of $22,750 at the start of each month for 6 months; "
        "invoices are due within 15 days.")
    assert _structured_payment_terms(PaymentTerms(type="deposit_monthly", advance_percent=20, monthly_ceiling=11400)) == (
        HOURLY_SENTENCE + " Monthly invoices will not exceed $11,400.")
    # the default T&M sentence (no ceiling) is still today's constant, byte for byte
    assert _structured_payment_terms(PaymentTerms(type="deposit_monthly", advance_percent=20)) == HOURLY_SENTENCE


PRE_RC3_MODEL = {"billing_rate": 150, "recommended_weekly_hours": 20, "weekly_burn": 3000, "timeline_weeks": 12, "total_hours": 240,
                 "total_budget": 36000, "milestones": [{"milestone": f"M{i}", "scope": "Build.", "tasks": [], "hours": 80,
                                                        "estimate": 12000, "notes": None} for i in (1, 2, 3)],
                 "deferred_items": [], "constraint_rationale": ""}
PRE_RC3_PRICING = (
    "| Milestone | Scope | Hours | Estimate | Notes |\n| --- | --- | ---: | ---: | --- |\n| M1 | Build. | 80 | $12,000 |  |\n"
    "| M2 | Build. | 80 | $12,000 |  |\n| M3 | Build. | 80 | $12,000 |  |\n\n| Pricing Summary | Amount |\n| --- | ---: |\n"
    "| Blended billing rate | $150/hr |\n| Total estimated hours | 240 |\n| Total estimated budget | $36,000 |\n"
    "| Recommended weekly burn | 20 hrs/week ($3,000/week) |\n| Estimated timeline | 12 weeks |\n\n"
    "Payment terms: Hoyack will invoice 20% of the approved project budget up front as a project deposit. After kickoff, Hoyack "
    "will invoice monthly based on time accrued.\n\nAdditional work should be approved in writing before Hoyack expands beyond "
    "the agreed scope.")


def test_pre_rc3_cost_model_prints_as_before():
    """A stored draft from before rc.3 (no payment_terms, no monthly fee) keeps today's Pricing and terms, and its T&M
    invoices run to the plan's end (the drawdown fix applies to every draft)."""
    model = PricingCostModel.model_validate(PRE_RC3_MODEL)
    assert model.payment_terms is None and model.monthly_fee is None and model.term_months is None
    assert pws._render_pricing_model_markdown(model, HOURLY_SENTENCE) == PRE_RC3_PRICING  # the default method is t_and_m
    draft = SimpleNamespace(pricing=PRE_RC3_PRICING, pricing_model=model)
    from app.services.engagement import from_pricing_model, resolve_schedule_terms_and_caption
    terms, caption = resolve_schedule_terms_and_caption(proposal_ns(), PROFILE, draft)
    assert (terms, caption) == (PaymentTerms(type="deposit_monthly", advance_percent=20), LEGACY_TERMS_SENTENCES[0])
    schedule = from_pricing_model(model, terms)
    assert (schedule.invoices[-1].label, schedule.invoices[-1].week, schedule.invoices[-1].cumulative) == ("Final", 12, 36000)


def test_chain_reads_the_cost_model_terms_before_the_default():
    fixed = PaymentTerms(type="net", advance_percent=20, net_days=30)
    model = PricingCostModel.model_validate({**PRE_RC3_MODEL, "payment_terms": fixed.model_dump()})
    draft = SimpleNamespace(pricing="x", pricing_model=model)
    default = CompanyProfile(default_payment_terms=PaymentTerms(type="deposit_monthly", advance_percent=10))
    assert resolve_schedule_terms(proposal_ns(), default, draft) == fixed
    stored = {"type": "substantial_completion", "advance_percent": 0, "net_days": 60}
    assert resolve_schedule_terms(proposal_ns(stored), default, draft).type == "substantial_completion"  # stored still wins
    assert resolve_schedule_terms(proposal_ns(upwork_safe=True), default, draft).type == "upwork_escrow"
    from app.services.export_check.facts import resolve_terms
    assert resolve_terms(proposal_ns(), default) == default.default_payment_terms  # no draft: engine and gov paths unchanged


@pytest.mark.parametrize("upwork_safe", [False, True])
def test_explicit_request_replaces_stored_terms_across_writer_and_export(session, monkeypatch, upwork_safe):
    from app.services import document_service, engagement_binding
    from app.services.company_profile import get_profile
    from app.services.export_check.facts import standard_facts

    proposal = seed(session, json.dumps({"type": "substantial_completion", "advance_percent": 50, "net_days": 60}))
    proposal.upwork_safe = upwork_safe
    proposal.msa_template = "none"
    session.add(proposal)
    session.commit()
    asked = PaymentTerms(type="net", advance_percent=0, net_days=30)
    run = write(session, monkeypatch, proposal, ProposalWriterRequest(force_llm=True, pricing_method="fixed_price", payment_terms=asked))
    assert proposal.payment_terms == asked.model_dump()
    draft = ProposalDraft.model_validate_json(run.output_json)
    resolved = asked.model_copy(update={"type": "upwork_escrow"}) if upwork_safe else asked
    assert draft.pricing_model.payment_terms == resolved
    assert _structured_payment_terms(resolved) in draft.pricing
    bound = engagement_binding.bind(session, proposal, draft, charts=False)
    schedule = bound.engagement["schedule"]
    assert schedule.terms == resolved and bound.engagement["terms_text"] == _structured_payment_terms(resolved)
    facts = standard_facts(proposal, session.get(Client, proposal.client_id), None, draft, "markdown", get_profile(session))
    assert facts.payment_terms == resolved
    glance = document_service._glance_body(proposal, bound)
    assert "Payment terms:" not in glance and "Month " not in glance and ("balance" if upwork_safe else "acceptance") in glance
    assert schedule.invoices[-1].week == schedule.timeline_weeks
    assert schedule.invoices[-1].cumulative == draft.pricing_model.total_budget
    assert document_service._pricing_text(proposal, bound).count("Payment terms:") == 1
    for invoice in schedule.invoices:
        assert f"${invoice.amount:,.0f}" in glance


@pytest.mark.parametrize("constraints,expected", [
    ("No deposit; invoice on substantial completion, net 30.", PaymentTerms(type="substantial_completion", advance_percent=0, net_days=30)),
    ("No deposit.", None),
])
def test_resolved_constraint_text_stays_authoritative_over_company_default(session, monkeypatch, constraints, expected):
    from app.services import engagement_binding
    from app.services.export_check.facts import standard_facts

    _with_default(monkeypatch, DEFAULT_TERMS)
    proposal = seed(session)
    proposal.msa_template = "none"
    session.add(proposal)
    session.commit()
    run = write(session, monkeypatch, proposal, ProposalWriterRequest(force_llm=True, adversarial_constraints=constraints))
    draft = ProposalDraft.model_validate_json(run.output_json)
    assert "will not invoice a project deposit" in draft.pricing
    bound = engagement_binding.bind(session, proposal, draft, charts=False)
    assert bound.engagement["schedule"].terms == expected
    assert standard_facts(proposal, session.get(Client, proposal.client_id), None, draft, "markdown", CompanyProfile(default_payment_terms=DEFAULT_TERMS)).payment_terms == expected
    assert bool(bound.engagement["schedule"].invoices) == (expected is not None)
    from app.services.document_service import _glance_body
    glance = _glance_body(proposal, bound)
    assert "Payment terms:" not in glance and "Ongoing support" not in glance
    assert ("| When | Invoice | Amount | Cumulative |" in glance) == (expected is not None)
    if expected is not None:
        assert "Substantial completion" in glance and "Deposit" not in glance


@pytest.mark.parametrize("amount,months", [("0", 6), ("100", 0), ("100", 121)])
def test_invalid_monthly_fee_text_returns_no_terms(amount, months):
    sentence = f"Payment terms: Hoyack will invoice a flat monthly fee of ${amount} at the start of each month for {months} months; invoices are due within 15 days."
    assert terms_from_pricing_text(sentence) is None


def monthly_writer_draft(*, cents=False):
    amounts = [80, 80, 80.01] if cents else [80, 80, 80]
    months, fee = (7, 5143.07) if cents else (6, 6000)
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=26,
                             total_hours=sum(amounts), total_budget=round(sum(amounts) * 150, 2), monthly_fee=fee,
                             term_months=months, milestones=[dict(milestone=f"M{i}", scope="Pilot", hours=h, estimate=h * 150)
                                                            for i, h in enumerate(amounts, 1)])
    return ProposalDraft(overview_objectives="Plan.", issues_you_face="Manual.", solutions_that_define_success="Automate.",
                         scope_limitations=[], pricing="Rendered.", pricing_model=model, adversarial_estimate_notes=[],
                         executive_summary="Pat, thank you. The next step is to approve this proposal.")


@pytest.mark.parametrize("source", ["request", "stored"])
@pytest.mark.parametrize("force_llm", [False, True])
@pytest.mark.parametrize("amount,months", [(5000, 6), (9000, 4)])
def test_writer_rejects_monthly_contract_conflict_before_save_or_fallback(session, monkeypatch, source, force_llm, amount, months):
    from sqlmodel import select
    from app.models import AgentRun, PricingModel

    requested = PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=amount, term_months=months, net_days=15)
    proposal = seed(session, requested.model_dump_json() if source == "stored" else None)
    proposal.pricing_method = "subscription"
    session.add(proposal)
    session.commit()
    candidate = monthly_writer_draft()
    before = candidate.model_dump()
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: candidate)
    request = ProposalWriterRequest(force_llm=force_llm, payment_terms=requested if source == "request" else None)
    with pytest.raises(ValueError, match="Monthly payment terms conflict.*Update"):
        pws.run_proposal_writer(session, proposal.id, request)
    assert candidate.model_dump() == before
    assert session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).all() == []
    run = session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).one()
    assert run.status == "failed" and run.output_json == "{}"
    assert "Monthly payment terms conflict" in run.error_message
    session.refresh(proposal)
    assert proposal.payment_terms == (requested.model_dump() if source == "stored" else None)


@pytest.mark.parametrize("source", ["request", "stored"])
@pytest.mark.parametrize("cents", [False, True])
def test_matching_monthly_writer_terms_reach_pricing_schedule_glance_and_export(session, monkeypatch, source, cents):
    from app.services import document_service, engagement_binding
    from app.services.export_check.facts import standard_facts

    candidate = monthly_writer_draft(cents=cents)
    model = candidate.pricing_model
    requested = PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=model.monthly_fee,
                             term_months=model.term_months, net_days=15)
    proposal = seed(session, requested.model_dump_json() if source == "stored" else None)
    proposal.pricing_method = "subscription"
    proposal.msa_template = "none"
    session.add(proposal)
    session.commit()
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: candidate)
    request = ProposalWriterRequest(force_llm=True, payment_terms=requested if source == "request" else None)
    run = pws.run_proposal_writer(session, proposal.id, request)
    assert run.status == "completed"
    draft = ProposalDraft.model_validate_json(run.output_json)
    assert draft.pricing_model.payment_terms == requested and _structured_payment_terms(requested) in draft.pricing
    bound = engagement_binding.bind(session, proposal, draft, charts=False)
    schedule = bound.engagement["schedule"]
    assert schedule.terms == requested and len(schedule.invoices) == requested.term_months
    assert schedule.invoices[0].week == 0 and schedule.invoices[-1].cumulative == model.total_budget
    assert all(abs(round(invoice.amount * 100) - round(requested.monthly_amount * 100)) <= 1 for invoice in schedule.invoices)
    assert standard_facts(proposal, session.get(Client, proposal.client_id), None, draft, "markdown", CompanyProfile()).payment_terms == requested
    glance = document_service._glance_body(proposal, bound)
    assert "Monthly invoice" in glance and "Payment terms:" not in glance
    assert bound.engagement["terms_text"] == _structured_payment_terms(requested)


# A plan under a month has a deposit and one final invoice, so its words name no monthly invoice.
def short_model(weeks: int = 3, **more) -> PricingCostModel:
    return PricingCostModel.model_validate({**PRE_RC3_MODEL, "timeline_weeks": weeks, **more})


ONE_INVOICE = ("Payment terms: Hoyack will invoice 20% of the approved project budget up front as a project deposit. After "
               "kickoff, Hoyack will send one final invoice when the work ends, based on time accrued.")


@pytest.mark.parametrize("weeks, planned, monthly", [
    (1, None, False), (4, None, False), (5, None, True), (12, None, True),
    (5, 4.2, False),  # the printed weeks are rounded up; the schedule runs to 4.2 weeks and has no monthly invoice
    (5, 4.6, True),
])
def test_only_a_plan_with_a_monthly_invoice_promises_monthly_invoices(weeks, planned, monthly):
    from app.services.engagement import from_pricing_model

    milestones = [{**m, "start_week": 0, "end_week": planned} for m in PRE_RC3_MODEL["milestones"]] if planned else PRE_RC3_MODEL["milestones"]
    model = short_model(weeks, milestones=milestones)
    pricing = pws._render_pricing_model_markdown(model, HOURLY_SENTENCE)
    terms = terms_from_pricing_text(pricing)
    assert terms == PaymentTerms(type="deposit_monthly", advance_percent=20)  # both wordings read back
    labels = [invoice.label for invoice in from_pricing_model(model, terms).invoices]
    assert ("Month 1" in labels) is monthly and labels[-1] == "Final"
    assert (HOURLY_SENTENCE in pricing) is monthly and (ONE_INVOICE in pricing) is not monthly
    assert ("monthly" in pricing) is monthly


@pytest.mark.parametrize("terms", [
    PaymentTerms(type="deposit_monthly", advance_percent=a, review_days=r, net_days=n, monthly_ceiling=c)
    for a in (0, 25) for r in (None, 5) for n in (None, 15) for c in (None, 11400)])
def test_one_final_invoice_round_trips(terms):
    pricing = pws._render_pricing_model_markdown(short_model(), _structured_payment_terms(terms))
    assert "onthly" not in pricing and "one final invoice when the work ends" in pricing
    assert ("The final invoice will not exceed $11,400." in pricing) is (terms.monthly_ceiling is not None)
    assert terms_from_pricing_text(pricing) == terms


@pytest.mark.parametrize("terms", [PaymentTerms(type="net", advance_percent=20, net_days=30),
                                   PaymentTerms(type="substantial_completion", advance_percent=0, net_days=30),
                                   PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=36000, term_months=1)])
def test_a_short_plan_keeps_every_other_kind_of_terms(terms):
    text = _structured_payment_terms(terms)
    assert text in pws._render_pricing_model_markdown(short_model(), text)


def test_one_final_invoice_speaks_in_the_firms_voice():
    from app.services.identity import ExportIdentity, identity_scope
    from app.services.settings_store import NEUTRAL_SETTINGS

    with identity_scope(ExportIdentity(NEUTRAL_SETTINGS.identity, None)):
        pricing = pws._render_pricing_model_markdown(short_model(), hourly_terms_sentence(HOYACK_SETTINGS.commercial))
    assert "After kickoff, we will send one final invoice when the work ends, based on time accrued." in pricing
