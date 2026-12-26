"""The quote block in the Pricing section and the Statement of Work (no database: fixtures are in memory)."""
from decimal import Decimal

from app.schemas.quote import QuoteTerms
from app.services import document_service, msa_fields, quote
from app.services.support_pricing import pricing_paragraph, support_terms
from tests.quote_fixtures import bind_schedule, draft_with, mixed_quote, pricing_model, quote_line

EXACT_BLOCK = """**Recurring services**

| Item | Qty | Unit price | Billing | Term | Amount per period |
| --- | ---: | ---: | --- | --- | ---: |
| Managed DevOps | 1 | $2,500.00 | Monthly | 12 months | $2,500.00 |

**Products and one-time fees**

| Item | Qty | Unit price | Amount |
| --- | ---: | ---: | ---: |
| Firewall appliance | 3 | $499.99 | $1,499.97 |

**Usage-based services**

| Item | Estimated qty | Unit price | Billing |
| --- | ---: | ---: | --- |
| Log storage | 50 GB | $0.40 per GB | Monthly, on actual usage |

**Options (not included in the amounts below)**

| Item | Qty | Unit price | Billing |
| --- | ---: | ---: | --- |
| Extended monitoring | 1 | $300.00 | Monthly |

| Quote Summary | Amount |
| --- | ---: |
| Services (hours-based, above) | $1,950.00 |
| Products and one-time fees | $1,499.97 |
| Total paid once | $3,449.97 |
| Monthly recurring | $2,500.00 |
| Annual recurring | $30,000.00 |
| First-year amount | $33,449.97 |
| Contract value over 12 months | $33,449.97 |
| Due at signing | $8,189.99 |

Recurring services run for an initial term of 12 months and then renew for successive 12-month terms unless either party gives notice. Due at signing covers the project deposit, 20% of products and one-time fees, and the first quarter of recurring services."""


def _only(proposal, *lines, **terms):
    proposal.quote_lines = list(lines)
    proposal.quote_terms_json = QuoteTerms(**{"term_months": 12, **terms}).model_dump_json()
    return proposal


def _monthly(proposal, **fields):
    return quote_line(0, "Managed DevOps", "recurring_service", "monthly", "1", "2500.00", proposal_id=proposal.id, **fields)


def test_no_lines_pricing_text_unchanged() -> None:
    proposal, draft = mixed_quote()
    proposal.quote_lines = []
    terms = support_terms(proposal, draft)
    expected = f"{draft.pricing.rstrip()}\n\n{pricing_paragraph(terms)}" if terms and "Ongoing support (optional):" not in draft.pricing else draft.pricing
    assert document_service._pricing_text(proposal, draft) == expected
    assert quote.quote_markdown(proposal, draft) == ""


def test_block_exact_copy() -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    assert quote.quote_markdown(proposal, draft) == EXACT_BLOCK


def test_pricing_text_puts_block_between_pricing_and_support() -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    text = document_service._pricing_text(proposal, draft)
    assert text.startswith(f"{draft.pricing.rstrip()}\n\n**Recurring services**")
    assert EXACT_BLOCK in text
    assert text.count("| Quote Summary | Amount |") == 1


def test_omits_empty_tables_and_zero_due() -> None:
    proposal, draft = mixed_quote()
    proposal.quote_lines = []
    _only(proposal, _monthly(proposal))
    draft = draft_with(None)
    block = quote.quote_markdown(proposal, draft)
    assert "**Products and one-time fees**" not in block and "**Usage-based services**" not in block
    assert "**Options" not in block
    assert block.startswith("**Recurring services**")
    assert "| Services (hours-based, above) |" not in block and "| Products and one-time fees |" not in block
    assert "| Monthly recurring | $2,500.00 |" in block and "| Contract value over 12 months | $30,000.00 |" in block
    assert "Due at signing" not in block
    assert block.endswith("unless either party gives notice.")


def test_renewal_sentences() -> None:
    proposal, draft = mixed_quote()
    for renewal, tail in (("renew", "and then renew for successive 12-month terms unless either party gives notice."),
                          ("month_to_month", "and then continue month to month until either party gives notice."),
                          ("end", "and then end unless renewed in writing.")):
        _only(proposal, _monthly(proposal), renewal=renewal)
        block = quote.quote_markdown(proposal, draft)
        assert f"Recurring services run for an initial term of 12 months {tail}" in block


def test_the_price_in_words_never_adds_a_monthly_price_without_its_months() -> None:
    proposal, draft = mixed_quote()
    assert quote.price_words(proposal, draft) == "$3,449.97 once and $2,500.00 a month for 12 months"
    _only(proposal, _monthly(proposal), quote_line(1, "Backups", "recurring_service", "annual", "1", "600.00", proposal_id=proposal.id))
    assert quote.price_words(proposal, None) == "$2,500.00 a month and $600.00 a year for 12 months"
    _only(proposal, _monthly(proposal), term_months=1, renewal="month_to_month")
    block = quote.quote_markdown(proposal, draft)
    assert quote.price_words(proposal, draft) == "$1,950.00 once and $2,500.00 a month, month to month"
    assert "| Month to month |" in block and "\n\nRecurring services run month to month until either party gives notice." in block
    assert "Contract value" not in block and "First-year" not in block and "1 months" not in block
    proposal.quote_lines = []
    assert quote.price_words(proposal, draft) == "$1,950.00"
    assert quote.price_words(proposal, None) is None


def test_the_terms_nobody_chose_are_open_only_while_a_price_recurs() -> None:
    proposal, draft = mixed_quote()
    proposal.quote_terms_json = None
    draft = draft.model_copy(update={"pricing_model": draft.pricing_model.model_copy(update={"engagement_term": None})})
    assert not quote.terms_said(proposal, draft) and quote.terms_open(proposal, draft)
    proposal.quote_lines = [line for line in proposal.quote_lines if line.billing == "one_time"]
    assert not quote.terms_open(proposal, draft)
    _only(proposal, _monthly(proposal))  # the same 12 months, and now somebody said so
    assert quote.terms_said(proposal, draft) and not quote.terms_open(proposal, draft)


def test_differing_terms_use_each_lines_own_term() -> None:
    proposal, draft = mixed_quote()
    _only(proposal, _monthly(proposal),
          quote_line(1, "Backups", "recurring_service", "monthly", "1", "100.00", proposal_id=proposal.id, term_months=24))
    block = quote.quote_markdown(proposal, draft)
    assert "| 12 months |" in block and "| 24 months |" in block
    assert "for the initial term shown for each item" in block
    assert "initial term of 12 months" not in block


def test_taxable_note() -> None:
    proposal, draft = mixed_quote()
    _only(proposal, _monthly(proposal))
    assert "Amounts exclude applicable sales tax." not in quote.quote_markdown(proposal, draft)
    _only(proposal, _monthly(proposal, taxable=True))
    assert quote.quote_markdown(proposal, draft).endswith("\n\nAmounts exclude applicable sales tax.")


def test_taxable_usage_line_sets_the_flag() -> None:
    proposal, draft = mixed_quote()
    usage = quote_line(0, "Log storage", "usage", "usage", "50", "0.40", proposal_id=proposal.id, unit="GB", taxable=True)
    _only(proposal, usage)
    assert quote.totals(proposal, draft).has_taxable is True
    assert "Amounts exclude applicable sales tax." in quote.quote_markdown(proposal, draft)
    optional = quote_line(0, "Log storage", "usage", "usage", "50", "0.40", proposal_id=proposal.id, unit="GB", taxable=True, optional=True)
    _only(proposal, optional)
    assert quote.totals(proposal, draft).has_taxable is False


def test_item_cell_sanitized() -> None:
    proposal, draft = mixed_quote()
    long = "x" * 121
    _only(proposal,
          quote_line(0, "A | B\nC", "one_time_fee", "one_time", "1", "10.00", proposal_id=proposal.id, description="Set  up\n| here"),
          quote_line(1, "Long", "one_time_fee", "one_time", "1", "10.00", proposal_id=proposal.id, description=long))
    block = quote.quote_markdown(proposal, draft)
    assert "| A B C — Set up here | 1 | $10.00 | $10.00 |" in block
    assert "| Long | 1 | $10.00 | $10.00 |" in block


def test_quantities_print_without_trailing_zeros() -> None:
    proposal, draft = mixed_quote()
    _only(proposal, quote_line(0, "Hours bank", "one_time_fee", "one_time", "2.5000", "10.00", proposal_id=proposal.id))
    assert "| Hours bank | 2.5 | $10.00 | $25.00 |" in quote.quote_markdown(proposal, draft)


def test_effective_terms_ignores_an_oversized_initial_term() -> None:
    proposal, draft = mixed_quote()
    proposal.quote_terms_json = None
    model = pricing_model(engagement_term={"initial_months": 121, "then": "renew"})
    assert quote.effective_terms(proposal, draft_with(model)) == QuoteTerms()


def test_zero_advance_omits_due_at_signing() -> None:
    proposal, _ = mixed_quote("one_time_percent")
    model = pricing_model(payment_terms={"type": "deposit_monthly", "advance_percent": 0})
    draft = bind_schedule(draft_with(model))
    block = quote.quote_markdown(proposal, draft)
    assert "Due at signing" not in block


def test_never_prints_cost() -> None:
    proposal, draft = mixed_quote()
    _only(proposal, quote_line(0, "Widget", "physical_good", "one_time", "1", "999.00", proposal_id=proposal.id, unit_cost=Decimal("1.00")))
    assert "$1.00" not in quote.quote_markdown(proposal, draft)
    assert "$1.00" not in document_service._pricing_text(proposal, draft)
    assert "$1.00" not in msa_fields._sow_values(proposal, draft, {})["sow_fees_rates_and_payment_terms"]


def test_engine_priced_block_once() -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    engine = draft.model_copy(update={"engine_run_id": "00000000-0000-0000-0000-000000000001",
                                      "engine_contract": {"fees": "Engine fees table", "schedule": "Engine schedule"}})
    assert document_service._pricing_text(proposal, engine).count("| Quote Summary | Amount |") == 1
    fees = msa_fields._sow_values(proposal, engine, {})["sow_fees_rates_and_payment_terms"]
    assert fees.count("| Quote Summary | Amount |") == 1
    assert fees.startswith("Engine fees table\n\n**Recurring services**")


def test_sow_contains_block() -> None:
    proposal, draft = mixed_quote("recurring_periods", "quarter")
    fees = msa_fields._sow_values(proposal, draft, {})["sow_fees_rates_and_payment_terms"]
    assert fees == f"{draft.pricing.strip()}\n\n{EXACT_BLOCK}"


def test_sow_without_lines_is_unchanged() -> None:
    proposal, draft = mixed_quote()
    proposal.quote_lines = []
    assert msa_fields._sow_values(proposal, draft, {})["sow_fees_rates_and_payment_terms"] == draft.pricing.strip()


def test_unbound_draft_does_not_crash_the_block() -> None:
    proposal, draft = mixed_quote("labor_only")
    unbound = draft.model_copy(update={"engagement": {"schedule": {"invoices": []}, "terms_text": ""}})
    assert "| Quote Summary | Amount |" in quote.quote_markdown(proposal, unbound)
