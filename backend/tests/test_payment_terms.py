import json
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


from app.schemas.payment_terms import PaymentTerms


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
