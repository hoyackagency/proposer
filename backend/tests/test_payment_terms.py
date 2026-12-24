import dataclasses
import json
import math
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.schemas.payment_terms import PaymentTerms, ResolvedTerms
from app.models import Campaign, Client, PricingModel, QARecord
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalWriterRequest
from sqlmodel import select
from tests.test_engagement_terms import seed, session  # noqa: F401
from app.schemas.org_settings import HourlyTerms
from app.services import proposal_writer_service as pws
from app.services.commercial import hourly_terms_sentence, subscription_prompt_sentence
from tests.settings_fixtures import HOYACK_SETTINGS

COMMERCIAL = HOYACK_SETTINGS.commercial
HOURLY_SENTENCE = hourly_terms_sentence(COMMERCIAL)

LMI_TERMS = (
    "5. Payment per milestone: 20% released and cleared before substantive work; 80% funded in Upwork escrow "
    "before the milestone starts, released on acceptance. LMI has 5 business days to review each delivery. "
    "30-day warranty per production release."
)


def terms(constraints: str) -> str:
    return pws._payment_terms_for_request(ProposalWriterRequest(adversarial_constraints=constraints), COMMERCIAL)


def test_escrow_constraints_produce_milestone_escrow_terms() -> None:
    text = terms(LMI_TERMS)
    assert text.startswith("Payment terms:")
    assert "20% of the milestone price is paid through Upwork as an advance" in text
    assert "80%" in text and "Upwork escrow" in text
    assert "released on acceptance" in text
    assert "5 business days" in text
    assert "warranty" not in text
    assert "monthly" not in text and "time accrued" not in text


def test_escrow_without_advance_funds_the_whole_milestone() -> None:
    text = terms("Milestones are funded in escrow and released on acceptance.")
    assert "100% of each milestone price" in text and "escrow" in text
    assert "advance" not in text
    assert "Upwork" not in text
    assert "business days" not in text and "warranty" not in text


def test_escrow_takes_the_advance_from_deposit_wording() -> None:
    text = terms("25% deposit per milestone, balance held in Upwork escrow. 10 business days to review.")
    assert "25% of the milestone price" in text and "75%" in text
    assert "10 business days" in text


def test_non_escrow_constraints_keep_existing_terms() -> None:
    assert terms("No deposit; invoice on substantial completion, net 30.").startswith(
        "Payment terms: Hoyack will not invoice a project deposit"
    )
    assert terms("Keep it short.") == HOURLY_SENTENCE


def test_upwork_escrow_advance_is_paid_through_upwork_not_invoiced() -> None:
    text = terms(LMI_TERMS)
    assert "paid through Upwork as an advance" in text and "invoice" not in text


def structured(**kw) -> str:
    return pws._payment_terms_for_request(ProposalWriterRequest(payment_terms=PaymentTerms(**kw), adversarial_constraints="No deposit; net 45."),
                                          COMMERCIAL)


def test_structured_upwork_escrow_ignores_constraint_text() -> None:
    text = structured(type="upwork_escrow", advance_percent=20, review_days=5)
    assert "20% of the milestone price is paid through Upwork as an advance" in text and "80%" in text
    assert "5 business days" in text and "net 45" not in text and "will not invoice a project deposit" not in text


def test_structured_deposit_monthly_substantial_completion_and_net() -> None:
    assert structured(type="deposit_monthly", advance_percent=25).startswith("Payment terms: Hoyack will invoice 25% of the approved project budget up front")
    sc = structured(type="substantial_completion", advance_percent=0, net_days=30)
    assert "upon substantial completion" in sc and "30 days" in sc and "deposit" not in sc
    net = structured(type="net", advance_percent=0, net_days=15)
    assert "on acceptance of each milestone" in net and "15 days" in net


def test_payment_terms_are_restored_from_the_run() -> None:
    from types import SimpleNamespace

    run = SimpleNamespace(input_json=json.dumps({"payment_terms": {"type": "net", "net_days": 15}}), output_json="{}", id=None)
    assert pws._writer_request_from_run(run).payment_terms == PaymentTerms(type="net", net_days=15)


def test_monthly_fee_terms_need_amount_and_term() -> None:
    for partial in ({}, {"monthly_amount": 22750}, {"term_months": 6}):
        with pytest.raises(ValidationError, match="monthly_fee terms need monthly_amount and term_months"):
            PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, **partial)
    terms = PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=22750, term_months=6)
    assert (terms.monthly_amount, terms.term_months, terms.monthly_ceiling) == (22750, 6, None)


def test_monthly_ceiling_and_amounts_are_positive() -> None:
    assert PaymentTerms(type="deposit_monthly", monthly_ceiling=11400).monthly_ceiling == 11400
    for bad in ({"monthly_ceiling": 0}, {"monthly_amount": -1}, {"term_months": 0}, {"term_months": 121}):
        with pytest.raises(ValidationError):
            PaymentTerms(type="deposit_monthly", **bad)


def test_pre_rc3_terms_json_dumps_unchanged() -> None:
    stored = '{"type":"upwork_escrow","advance_percent":25.0,"review_days":null,"net_days":null}'
    assert PaymentTerms.model_validate_json(stored).model_dump_json() == stored
    assert PaymentTerms(type="net", net_days=30).model_dump() == {"type": "net", "advance_percent": 20, "review_days": None,
                                                                    "net_days": 30}


def test_resolved_terms_is_a_frozen_record() -> None:
    resolved = ResolvedTerms(terms=None, text="Payment terms: x.", source="escrow_constraints")
    assert (resolved.terms, resolved.text, resolved.source) == (None, "Payment terms: x.", "escrow_constraints")
    with pytest.raises(dataclasses.FrozenInstanceError):
        resolved.text = "other"


FIXED_SENTENCE = "Payment terms: Hoyack will invoice on acceptance of each milestone, with payment due 30 days after invoice."
FIXED_DEPOSIT_SENTENCE = ("Payment terms: Hoyack will invoice 20% of the approved project budget up front as a project deposit, "
                          "credited against the milestone acceptance invoices. Hoyack will invoice on acceptance of each milestone, "
                          "with payment due 30 days after invoice.")
SUBSCRIPTION_SENTENCE = ("Payment terms: Hoyack will invoice a flat monthly fee of $22,750 at the start of each month for 6 months; "
                         "invoices are due within 15 days.")
CEILING_SENTENCE = HOURLY_SENTENCE + " Monthly invoices will not exceed $11,100."


def model_380(**over) -> PricingCostModel:
    """22's shape: 380 h at $175 = $66,500, opening pace 15 h/week (burn $2,625). The plan's own week costs
    $2,558, so its monthly ceiling is $11,083 -> $11,100."""
    ms = [dict(milestone=n, scope=n, hours=h, estimate=h * 175) for n, h in
          (("Discovery", 60), ("Booking engine", 120), ("Direct booking launch", 100), ("Optimisation", 100))]
    base = dict(billing_rate=175, recommended_weekly_hours=15, weekly_burn=2625, timeline_weeks=26, total_hours=380,
                total_budget=66500, milestones=ms)
    return PricingCostModel(**{**base, **over})


def model_sub(**over) -> PricingCostModel:
    """24's shape: $22,750/month for 6 months = $136,500 at $175 and 30 h/week."""
    ms = [dict(milestone=n, scope=n, hours=390, estimate=68250) for n in ("Platform", "Operations")]
    base = dict(billing_rate=175, recommended_weekly_hours=30, weekly_burn=5250, timeline_weeks=26, total_hours=780,
                total_budget=136500, milestones=ms, monthly_fee=22750, term_months=6)
    return PricingCostModel(**{**base, **over})


def prop(**kw):
    return SimpleNamespace(**{"payment_terms": None, "upwork_safe": False, "pricing_method": "auto", "notes": None, **kw})


def resolve(method=None, *, proposal=None, constraints="", discovery="", commercial=None, cost_model=None, **request):
    return pws.resolve_payment_terms(ProposalWriterRequest(pricing_method=method, **request), proposal or prop(), [], constraints,
                                     commercial or COMMERCIAL, cost_model=cost_model, discovery=discovery)


def with_hourly(advance_percent, net_days):
    """The Hoyack commercial group with other hourly terms (what an owner sets in Settings, Proposals, Commercial)."""
    terms = COMMERCIAL.payment_terms.model_copy(update={"hourly": HourlyTerms(advance_percent=advance_percent, net_days=net_days)})
    return COMMERCIAL.model_copy(update={"payment_terms": terms})


def finalize(session, proposal, model, *, method, answers=(), **request):
    proposal.pricing_method = method
    proposal.billing_rate_override = model.billing_rate  # the firm's own rate is the one these models are priced at
    session.add(proposal)
    for answer in answers:
        session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="rfp", question="RFP", answer=answer))
    session.commit()
    draft = ProposalDraft(overview_objectives="Plan.", issues_you_face="Manual.", solutions_that_define_success="Automate.",
                          scope_limitations=[], pricing="Rendered.", pricing_model=model, adversarial_estimate_notes=[],
                          research_plan=[], executive_summary="Pat, thank you. The next step is to approve this proposal.")
    client = session.get(Client, proposal.client_id)
    return pws._finalize_client_facing_draft(draft, client, ProposalWriterRequest(**request), proposal=proposal, session=session)


def test_fixed_price_takes_a_credited_20_percent_deposit():
    r = resolve("fixed_price")
    assert r == ResolvedTerms(PaymentTerms(type="net", advance_percent=20, net_days=30), FIXED_DEPOSIT_SENTENCE, "method")
    assert COMMERCIAL.payment_terms.fixed_price.deposit_percent == 20


@pytest.mark.parametrize("ask", ["Fees are payable at each gate.", "Payment by milestone.", "We pay per milestone on acceptance."])
def test_fixed_price_with_a_gate_payment_ask_has_no_deposit(ask):
    for where in ({"discovery": ask}, {"constraints": ask}):
        r = resolve("fixed_price", **where)
        assert (r.terms, r.text) == (PaymentTerms(type="net", advance_percent=0, net_days=30), FIXED_SENTENCE)


def test_subscription_bills_the_flat_monthly_fee():
    r = resolve("subscription", cost_model=model_sub())
    assert r.terms == PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=22750, term_months=6)
    assert (r.text, r.source) == (SUBSCRIPTION_SENTENCE, "method")


def test_subscription_before_pricing_prints_the_method_generic_sentence():
    assert resolve("subscription") == ResolvedTerms(None, subscription_prompt_sentence(COMMERCIAL), "method")


def test_t_and_m_is_todays_deposit_and_accrual():
    assert resolve("t_and_m") == ResolvedTerms(PaymentTerms(type="deposit_monthly", advance_percent=20), HOURLY_SENTENCE, "method")
    assert resolve(None).text == HOURLY_SENTENCE  # "auto" everywhere means t_and_m


def test_t_and_m_uses_the_company_default_percent_and_days_only():
    commercial = with_hourly(10, 45)
    assert resolve("t_and_m", commercial=commercial).terms == PaymentTerms(type="deposit_monthly", advance_percent=10, net_days=45)
    assert resolve("fixed_price", commercial=commercial).terms == PaymentTerms(type="net", advance_percent=20, net_days=30)


def test_monthly_cap_in_the_discovery_text_alone_sets_the_ceiling():
    model = model_380()
    r = resolve("t_and_m", discovery="Please propose a monthly cap.", cost_model=model)
    assert r.terms.monthly_ceiling == 11100 == math.ceil(66500 / 26 * 52 / 12 / 100) * 100
    assert r.text == CEILING_SENTENCE
    assert resolve("t_and_m", cost_model=model).terms.monthly_ceiling is None           # no ask, no ceiling
    assert resolve("t_and_m", cost_model=model, target_monthly_budget=12000).terms.monthly_ceiling == 11100
    assert resolve("t_and_m", constraints="Monthly cap applies.", cost_model=model).terms.monthly_ceiling == 11100


def test_stored_and_request_terms_still_win():
    stored = {"type": "substantial_completion", "advance_percent": 0, "net_days": 60}
    r = resolve("fixed_price", proposal=prop(payment_terms=stored))
    assert (r.terms, r.source) == (PaymentTerms.model_validate(stored), "proposal")
    asked = PaymentTerms(type="net", advance_percent=10, net_days=45)
    r = resolve("subscription", proposal=prop(payment_terms=stored), payment_terms=asked)
    assert (r.terms, r.source) == (asked, "request")


def test_upwork_safe_turns_any_terms_into_upwork_terms():
    r = resolve("fixed_price", proposal=prop(upwork_safe=True))
    assert (r.terms.type, r.terms.advance_percent, r.source) == ("upwork_escrow", 20, "upwork")
    r = resolve("fixed_price", proposal=prop(upwork_safe=True), payment_terms=PaymentTerms(type="net", advance_percent=0, net_days=30))
    assert r.terms.type == "upwork_escrow" and "Upwork escrow" in r.text and "invoice" not in r.text and "30 days" not in r.text
    r = resolve("t_and_m", proposal=prop(upwork_safe=True), payment_terms=PaymentTerms(type="net", advance_percent=0, net_days=30))
    assert r.terms.type == "upwork_hourly" and "Upwork hourly contract" in r.text and "invoice" not in r.text and "30 days" not in r.text


def test_constraint_text_steps_are_unchanged():
    r = resolve("fixed_price", constraints="20% advance per milestone, the rest in Upwork escrow.")
    assert (r.terms, r.source) == (None, "escrow_constraints") and "paid through Upwork as an advance" in r.text
    r = resolve("fixed_price", constraints="No deposit; invoice on substantial completion, net 30.")
    assert (r.terms, r.source) == (None, "constraint_text") and r.text.startswith("Payment terms: Hoyack will not invoice a project deposit")


def test_value_pricing_and_license_keep_todays_terms():
    for method in ("value_pricing", "license"):
        assert resolve(method).text == HOURLY_SENTENCE
        # the hourly terms: the organization's default can only be deposit_monthly now (another type is refused, 422)
        assert resolve(method, commercial=with_hourly(10, 45)).terms == PaymentTerms(type="deposit_monthly", advance_percent=10, net_days=45)


def test_planning_keeps_its_own_terms():
    r = resolve("fixed_price", engagement_kind="greenfield")
    assert (r.terms, r.text, r.source) == (None, pws._payment_terms_for_request(ProposalWriterRequest(engagement_kind="greenfield"), COMMERCIAL), "planning")


def test_effective_pricing_method_skips_auto():
    sub = [Campaign(name="c", default_pricing_method="subscription")]
    assert pws.effective_pricing_method(ProposalWriterRequest(pricing_method="auto"), prop(pricing_method="fixed_price"), sub) == "fixed_price"
    assert pws.effective_pricing_method(ProposalWriterRequest(), prop(), sub) == "subscription"
    assert pws.effective_pricing_method(ProposalWriterRequest(), prop(), []) == "t_and_m"
    assert pws.effective_pricing_method(None, None, []) == "t_and_m"


def test_discovery_text_reads_notes_and_answers():
    qa = [SimpleNamespace(question_key="solution_costs", answer="Payable at each gate."), SimpleNamespace(question_key="goal", answer=None)]
    assert pws.discovery_text(prop(notes="RFP notes."), qa) == "RFP notes.\nPayable at each gate."


def test_resolve_payment_terms_alias_is_request_then_stored_then_upwork(session):  # noqa: F811
    proposal = seed(session, '{"type": "net", "advance_percent": 10, "net_days": 45}')
    assert pws._resolve_payment_terms(ProposalWriterRequest(), proposal) == PaymentTerms(type="net", advance_percent=10, net_days=45)
    bare = seed(session)
    assert pws._resolve_payment_terms(ProposalWriterRequest(pricing_method="fixed_price"), bare) is None  # the method is finalisation's


def test_finalised_fixed_price_stores_and_prints_milestone_terms(session):  # noqa: F811
    d = finalize(session, seed(session), model_380(), method="fixed_price")
    assert d.pricing_model.payment_terms == PaymentTerms(type="net", advance_percent=20, net_days=30)
    assert FIXED_DEPOSIT_SENTENCE in d.pricing and d.pricing.count("Payment terms:") == 1
    assert "| Fixed price | $66,500 |" in d.pricing and "| Pace | 14.62 hrs/week |" in d.pricing
    assert "Recommended weekly burn" not in d.pricing and "| Total estimated budget |" not in d.pricing


def test_finalised_fixed_price_with_a_gate_ask_has_no_deposit(session):  # noqa: F811
    d = finalize(session, seed(session), model_380(), method="fixed_price", answers=["Fees are payable at each gate."])
    assert d.pricing_model.payment_terms.advance_percent == 0 and FIXED_SENTENCE in d.pricing and "deposit" not in d.pricing


def test_finalised_subscription_prints_the_monthly_fee(session):  # noqa: F811
    d = finalize(session, seed(session), model_sub(), method="subscription")
    assert d.pricing_model.payment_terms.type == "monthly_fee" and SUBSCRIPTION_SENTENCE in d.pricing
    assert "| Monthly fee | $22,750/month for 6 months |" in d.pricing and "| Pace | 30 hrs/week |" in d.pricing
    assert "| Total estimated budget | $136,500 |" in d.pricing and "Recommended weekly burn" not in d.pricing


def test_finalised_t_and_m_keeps_todays_rows_and_adds_the_asked_ceiling(session):  # noqa: F811
    d = finalize(session, seed(session), model_380(), method="t_and_m", answers=["Please propose a monthly cap."])
    assert d.pricing_model.payment_terms == PaymentTerms(type="deposit_monthly", advance_percent=20, monthly_ceiling=11100)
    assert CEILING_SENTENCE in d.pricing and "| Recommended weekly burn | 14.62 hrs/week ($2,558/week) |" in d.pricing


def test_monthly_fee_is_dropped_off_subscription(session):  # noqa: F811
    d = finalize(session, seed(session), model_380(monthly_fee=5000, term_months=12), method="fixed_price")
    assert (d.pricing_model.monthly_fee, d.pricing_model.term_months) == (None, None)


def test_monthly_fee_follows_a_renormalised_total(session):  # noqa: F811
    skewed = model_sub(milestones=[dict(milestone="Platform", scope="p", hours=400, estimate=1), dict(milestone="Ops", scope="o", hours=400, estimate=1)])
    d = finalize(session, seed(session), skewed, method="subscription")
    assert d.pricing_model.total_budget == 140000 and d.pricing_model.monthly_fee == 23333.33  # 800 h x $175 / 6


def test_saved_cost_model_records_the_resolved_deposit(session):  # noqa: F811
    proposal = seed(session)
    d = finalize(session, proposal, model_380(), method="fixed_price", answers=["Payment by milestone."])
    assert pws._save_ai_cost_model(session, proposal.id, d.pricing_model).deposit_percentage == 0.0
    assert pws._save_ai_cost_model(session, proposal.id, model_380()).deposit_percentage == 0.20  # no resolved terms: today's 20%


def test_subscription_product_must_equal_the_total():
    checks = pws.PricingChecks(target_budget=None, target_monthly_budget=None, pace=None, start_date=None, blackouts=(), method="subscription")
    data = model_sub(total_budget=136000).model_dump(mode="json")
    assert "monthly_fee × term_months is $136,500, not total_budget $136,000" in pws._unpriced_figures(data, checks)
    data["total_budget"] = 136500.6
    assert pws._unpriced_figures(data, checks) == []  # within $1
    data.pop("monthly_fee")
    assert "monthly_fee is missing" in pws._unpriced_figures(data, checks)
    assert pws._unpriced_figures(data, replace(checks, method="t_and_m")) == []
    assert pws._unpriced_figures(data) == []  # checks=None: gov, unchanged


@pytest.mark.parametrize("method,constraints", [
    ("fixed_price", "No deposit; invoice on substantial completion, net 30."),
    ("fixed_price", "No deposit."),
    ("subscription", ""),
    ("fixed_price", "25% deposit per milestone, balance in escrow. 5 business days to review."),
])
def test_upwork_override_also_handles_unstructured_and_prepricing_text(method, constraints):
    r = resolve(method, constraints=constraints, proposal=prop(upwork_safe=True))
    assert r.source == "upwork" and r.terms.type == "upwork_escrow"
    assert "Upwork escrow" in r.text and "invoice" not in r.text and "net 30" not in r.text
    assert r.terms.advance_percent == (25 if "25%" in constraints else 0)
    if "5 business days" in constraints:
        assert r.terms.review_days == 5 and "5 business days" in r.text


def test_monthly_terms_conflict_is_rejected_by_direct_render_and_save(session):
    conflicting = PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=20000, term_months=6)
    priced = model_sub(payment_terms=conflicting)
    with pytest.raises(ValueError, match="Monthly payment terms conflict.*Update"):
        pws._render_pricing_model_markdown(priced, pws._structured_payment_terms(conflicting), method="subscription")
    proposal = seed(session)
    with pytest.raises(ValueError, match="Monthly payment terms conflict.*Update"):
        pws._save_ai_cost_model(session, proposal.id, priced)
    assert session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).all() == []


def test_direct_pricing_render_rejects_conflicting_monthly_sentence():
    conflicting = PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=20000, term_months=6)
    with pytest.raises(ValueError, match="Monthly payment terms conflict.*Update"):
        pws._render_pricing_model_markdown(model_sub(), pws._structured_payment_terms(conflicting), method="subscription")


def test_method_monthly_fee_uses_cent_rounding_even_when_model_drift_is_under_one_dollar(session):
    draft = finalize(session, seed(session), model_sub(monthly_fee=22750.10), method="subscription")
    assert draft.pricing_model.total_budget == 136500
    assert draft.pricing_model.monthly_fee == 22750
    assert draft.pricing_model.payment_terms.monthly_amount == 22750
