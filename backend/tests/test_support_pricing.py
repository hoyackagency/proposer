from decimal import Decimal
from pathlib import Path

import pytest

from app.models import Client, Proposal
from app.schemas.proposal_writer import PlanningDraft, PricingCostModel, ProposalDraft
from app.services import support_pricing as sp


def draft(total: float, cls=ProposalDraft) -> ProposalDraft:
    return cls(
        overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=[],
        pricing="| Total estimated budget | $x |", executive_summary="e", adversarial_estimate_notes=[],
        pricing_model=PricingCostModel(billing_rate=160, total_budget=total, milestones=[dict(milestone="M1", scope="s", hours=1, estimate=total)]),
    )


def proposal(percent=15.0) -> Proposal:
    return Proposal(client_id=Client().id, title="P", support_annual_percent=percent)


def test_one_million_gives_150k_a_year_in_12_500_monthly_payments() -> None:
    terms = sp.support_terms(proposal(), draft(1_000_000))
    assert terms.total == Decimal("1000000") and terms.annual == Decimal("150000.00")
    assert terms.monthly == Decimal("12500.00") and terms.final_monthly == Decimal("12500.00")


def test_lmi_total_uses_the_displayed_whole_dollar_total_and_balances_the_year() -> None:
    terms = sp.support_terms(proposal(), draft(735726.4))
    assert terms.total == Decimal("735726") and terms.annual == Decimal("110358.90")
    assert terms.monthly == Decimal("9196.58") and terms.final_monthly == Decimal("9196.52")
    assert terms.monthly * 11 + terms.final_monthly == terms.annual


def test_off_when_unset_zero_planning_or_no_total() -> None:
    assert sp.support_terms(proposal(None), draft(1000)) is None
    assert sp.support_terms(proposal(0), draft(1000)) is None
    assert sp.support_terms(proposal(), draft(0)) is None
    assert sp.support_terms(proposal(), draft(1000, PlanningDraft)) is None
    assert sp.support_terms(proposal(), None) is None


def test_pricing_paragraph_and_sow_sentence() -> None:
    terms = sp.support_terms(proposal(), draft(735726.4))
    paragraph = sp.pricing_paragraph(terms)
    assert paragraph.startswith("Ongoing support (optional):") and "15% of the total project price per year" in paragraph
    assert "warrant" not in paragraph.lower() and "warrant" not in sp.sow_sentence(terms).lower()
    assert "$110,358.90 per year" in paragraph and "12 monthly installments of $9,196.58" in paragraph and "$9,196.52" in paragraph
    sentence = sp.sow_sentence(terms)
    assert "$110,358.90 per year" in sentence and "Section 2.3" in sentence


def test_even_split_does_not_mention_a_different_final_installment() -> None:
    assert "final" not in sp.pricing_paragraph(sp.support_terms(proposal(), draft(1_000_000)))


def test_new_proposals_default_to_15_percent() -> None:
    assert Proposal(client_id=Client().id, title="t").support_annual_percent == 15.0


def test_markdown_pricing_and_sow_carry_the_support_offer(tmp_path) -> None:
    import app.services.document_service as docs
    from app.services import msa_fields as mf

    p, d = proposal(), draft(735726.4)
    priced = docs._pricing_text(p, d)
    assert priced.startswith(d.pricing) and "Ongoing support (optional):" in priced
    support = mf.msa_field_values(p, Client(company_name="LMI"), d)["sow_support_and_maintenance"]
    assert "$110,358.90 per year" in support and "quoted on request" not in support
    assert docs._pricing_text(proposal(None), d) == d.pricing


def test_pricing_text_appends_the_support_paragraph_once() -> None:
    from app.services.document_service import _pricing_text
    p, d = proposal(), draft(735726.4)
    once = _pricing_text(p, d)
    assert _pricing_text(p, d.model_copy(update={"pricing": once})).count("Ongoing support (optional):") == 1
