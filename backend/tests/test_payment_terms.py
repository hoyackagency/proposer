import dataclasses
import json

import pytest
from pydantic import ValidationError

from app.schemas.payment_terms import PaymentTerms, ResolvedTerms
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import proposal_writer_service as pws

LMI_TERMS = (
    "5. Payment per milestone: 20% released and cleared before substantive work; 80% funded in Upwork escrow "
    "before the milestone starts, released on acceptance. LMI has 5 business days to review each delivery. "
    "30-day warranty per production release."
)


def terms(constraints: str) -> str:
    return pws._payment_terms_for_request(ProposalWriterRequest(adversarial_constraints=constraints))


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
    assert terms("Keep it short.") == pws.PRICING_PAYMENT_TERMS


def test_upwork_escrow_advance_is_paid_through_upwork_not_invoiced() -> None:
    text = terms(LMI_TERMS)
    assert "paid through Upwork as an advance" in text and "invoice" not in text


def structured(**kw) -> str:
    return pws._payment_terms_for_request(ProposalWriterRequest(payment_terms=PaymentTerms(**kw), adversarial_constraints="No deposit; net 45."))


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
