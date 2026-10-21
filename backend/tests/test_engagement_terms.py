import json
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine

import app.services.proposal_writer_service as pws
from app.models import Client, Proposal, QARecord
from app.schemas.company_profile import CompanyProfile
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalWriterRequest
from app.services.engagement import resolve_schedule_terms, terms_from_pricing_text
from app.services.proposal_writer_service import PRICING_PAYMENT_TERMS, _escrow_text, _structured_payment_terms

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
    assert terms_from_pricing_text(PRICING_PAYMENT_TERMS) == PaymentTerms(type="deposit_monthly", advance_percent=20)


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
    return SimpleNamespace(payment_terms=terms, upwork_safe=upwork_safe)


def test_chain_prefers_stored():
    stored = {"type": "net", "advance_percent": 10, "net_days": 45}
    got = resolve_schedule_terms(proposal_ns(stored), PROFILE, SimpleNamespace(pricing=_structured_payment_terms(PaymentTerms(type="substantial_completion"))))
    assert got == PaymentTerms(type="net", advance_percent=10, net_days=45)


def test_chain_falls_back_to_text_then_none():
    draft = SimpleNamespace(pricing=PRICING_PAYMENT_TERMS)
    assert resolve_schedule_terms(proposal_ns(), PROFILE, draft) == PaymentTerms(type="deposit_monthly", advance_percent=20)
    assert resolve_schedule_terms(proposal_ns(), PROFILE, SimpleNamespace(pricing="nothing here")) is None


def test_chain_upwork_safe_escrow_text():
    draft = SimpleNamespace(pricing=_escrow_text(20, "Upwork escrow"))
    got = resolve_schedule_terms(proposal_ns(upwork_safe=True), PROFILE, draft)
    assert got is not None and got.type == "upwork_escrow" and got.advance_percent == 20


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key: {"hermes_profile": "proposal-writer", "default_weekly_hours": 15})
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


def test_writer_stores_rendered_terms(session, monkeypatch):
    proposal = seed(session)
    terms = PaymentTerms(type="net", advance_percent=10, net_days=45)
    write(session, monkeypatch, proposal, ProposalWriterRequest(force_llm=True, payment_terms=terms))
    assert proposal.payment_terms == terms.model_dump()


def test_writer_keeps_existing_terms(session, monkeypatch):
    existing = {"type": "substantial_completion", "advance_percent": 0, "review_days": None, "net_days": 60}
    proposal = seed(session, json.dumps(existing))
    write(session, monkeypatch, proposal, ProposalWriterRequest(force_llm=True, payment_terms=PaymentTerms(type="net", net_days=45)))
    assert proposal.payment_terms == existing


# WS12 final fix 3: only terms the request itself carried are stored; the Upwork-safe override and the company default
# stay derived.
DEFAULT_TERMS = PaymentTerms(type="net", advance_percent=10, net_days=30)


def _with_default(monkeypatch, terms):
    import app.services.company_profile as company_profile

    monkeypatch.setattr(company_profile, "get_profile", lambda _session: CompanyProfile(default_payment_terms=terms))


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
