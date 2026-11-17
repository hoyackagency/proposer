"""Task 2: quote math. Pure functions over in-memory Proposal, QuoteLine and ProposalDraft objects."""
from decimal import Decimal as D
from uuid import uuid4

from app.models.proposal import Proposal
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import EngagementTerm
from app.schemas.quote import QuoteTerms
from app.services import quote
from tests.quote_fixtures import bind_schedule, draft_with, mixed_quote, pricing_model, quote_line


def _proposal(*lines, terms: QuoteTerms | None = None) -> Proposal:
    proposal = Proposal(client_id=uuid4(), title="t")
    proposal.quote_lines = [line for line in lines]
    proposal.quote_terms_json = terms.model_dump_json() if terms else None
    return proposal


def _no_labor():
    return draft_with(None)


def test_no_lines_no_model():
    proposal = _proposal()
    t = quote.totals(proposal, None)
    assert not quote.has_quote(proposal)
    assert (t.labor_total, t.one_time_lines, t.one_time_total, t.monthly_recurring, t.annual_recurring) == (D(0),) * 5
    assert (t.first_year_total, t.contract_value, t.labor_deposit, t.lines_deposit, t.due_at_signing) == (D(0),) * 5
    assert t.term_months == 12 and t.advance_percent == 0 and t.has_taxable is False
    assert quote.labor_lines(None) == [] and quote.labor_lines(_no_labor()) == []


def test_labor_projection():
    draft = draft_with(pricing_model())
    views = quote.labor_lines(draft)
    assert [v.name for v in views] == ["Discovery", "Build"]
    assert views[1].quantity == D("5.5") and views[1].amount == D("700.00") and views[1].unit_price == D("125.00")
    assert all(v.kind == "labor" and v.unit == "hour" and v.billing == "one_time" and v.id is None for v in views)
    assert views[0].scope_ref == "Map the estate" and views[0].quantity_basis == "pricing_model"
    assert quote.totals(_proposal(), draft).labor_total == D("1950.00")
    with_run = draft.model_copy(update={"engine_run_id": "run-7"})
    assert {v.quantity_basis for v in quote.labor_lines(with_run)} == {"engine:run-7"}


def test_monthly_service_12_months():
    proposal = _proposal(quote_line(0, "Svc", "recurring_service", "monthly", "1", "2500"))
    t = quote.totals(proposal, None)
    (view,) = quote.stored_lines(proposal, quote.effective_terms(proposal, None))
    assert (t.monthly_recurring, t.annual_recurring, t.first_year_total, t.contract_value) == (D(2500), D(30000), D(30000), D(30000))
    assert view.periods == 12 and view.contract_value == D("30000.00") and view.id is not None


def test_quarterly_on_10_month_term():
    proposal = _proposal(quote_line(0, "Svc", "recurring_service", "quarterly", "1", "900"), terms=QuoteTerms(term_months=10))
    t = quote.totals(proposal, None)
    (view,) = quote.stored_lines(proposal, quote.effective_terms(proposal, None))
    assert view.periods == 4 and view.contract_value == D("3600.00")
    assert (t.annual_recurring, t.first_year_total, t.contract_value, t.term_months) == (D(3600), D(3600), D(3600), 10)


def test_24_month_term_first_year_is_12_periods():
    proposal = _proposal(quote_line(0, "Svc", "recurring_service", "monthly", "1", "100"), terms=QuoteTerms(term_months=24))
    t = quote.totals(proposal, None)
    assert (t.first_year_total, t.contract_value, t.term_months) == (D(1200), D(2400), 24)


def test_line_term_overrides_terms_and_sets_term_months():
    proposal = _proposal(quote_line(0, "A", "recurring_service", "monthly", "1", "100", term_months=36),
                         quote_line(1, "B", "recurring_service", "monthly", "1", "10"))
    t = quote.totals(proposal, None)
    assert t.term_months == 36 and t.contract_value == D(3600) + D(120)


def test_mixed_quote():
    proposal, draft = mixed_quote()
    t = quote.totals(proposal, draft)
    assert quote.has_quote(proposal)
    assert (t.labor_total, t.one_time_lines, t.one_time_total) == (D("1950.00"), D("1499.97"), D("3449.97"))
    assert (t.monthly_recurring, t.annual_recurring) == (D("2500.00"), D("30000.00"))
    assert (t.first_year_total, t.contract_value) == (D("33449.97"), D("33449.97"))
    assert t.has_taxable is False
    # The optional and usage lines still appear in the views but change no total.
    views = quote.stored_lines(proposal, quote.effective_terms(proposal, draft))
    assert [v.name for v in views] == ["Managed DevOps", "Firewall appliance", "Extended monitoring", "Log storage"]
    assert views[3].contract_value == D(0) and views[3].amount == D("20.00")
    proposal.quote_lines = [proposal.quote_lines[0], proposal.quote_lines[1]]
    assert quote.totals(proposal, draft) == t


def test_taxable_counts_only_priced_lines():
    taxable = quote_line(0, "Box", "physical_good", "one_time", "1", "10", taxable=True)
    assert quote.totals(_proposal(taxable), None).has_taxable is True
    optional = quote_line(0, "Box", "physical_good", "one_time", "1", "10", taxable=True, optional=True)
    assert quote.totals(_proposal(optional), None).has_taxable is False


def test_deposit_bases():
    cases = [("labor_only", None, "0", "390.00"), ("one_time_percent", None, "299.99", "689.99"),
             ("contract_value_percent", None, "6299.99", "6689.99"), ("recurring_periods", "quarter", "7799.99", "8189.99")]
    for basis, period, lines_deposit, due in cases:
        proposal, draft = mixed_quote(basis, period)
        t = quote.totals(proposal, draft)
        assert (t.advance_percent, t.labor_deposit) == (D(20), D("390.00")), basis
        assert (t.lines_deposit, t.due_at_signing) == (D(lines_deposit), D(due)), basis
        proposal, draft = mixed_quote(basis, period, bound=False)
        assert quote.totals(proposal, draft).labor_deposit == D(0), basis
        assert quote.totals(proposal, draft).advance_percent == D(20), basis
        for line in proposal.quote_lines:
            line.deposit_included = False
        t = quote.totals(proposal, draft)
        assert t.lines_deposit == D(0) and t.due_at_signing == D(0), basis


def test_recurring_periods_capped_at_contract_value():
    terms = QuoteTerms(term_months=2, deposit_basis="recurring_periods", deposit_period="year")
    proposal = _proposal(quote_line(0, "Svc", "recurring_service", "monthly", "1", "100"), terms=terms)
    draft = draft_with(pricing_model(payment_terms=PaymentTerms(type="deposit_monthly", advance_percent=20)))
    assert quote.totals(proposal, draft).lines_deposit == D("200.00")


def test_zero_advance():
    for basis, period in (("one_time_percent", None), ("contract_value_percent", None)):
        proposal, draft = mixed_quote(basis, period, bound=False)
        draft = draft.model_copy(update={"pricing_model": draft.pricing_model.model_copy(
            update={"payment_terms": PaymentTerms(type="upwork_hourly")})})
        t = quote.totals(proposal, draft)
        assert t.advance_percent == D(0) and t.lines_deposit == D(0) and t.due_at_signing == D(0)


def test_advance_percent_fallbacks():
    proposal = _proposal(terms=QuoteTerms())
    assert quote.totals(proposal, draft_with(pricing_model(payment_terms=None))).advance_percent == D(0)
    proposal.payment_terms_json = PaymentTerms(type="deposit_monthly", advance_percent=35).model_dump_json()
    assert quote.totals(proposal, draft_with(pricing_model(payment_terms=None))).advance_percent == D(35)
    assert quote.totals(proposal, None).advance_percent == D(35)


def test_effective_terms_precedence():
    model = pricing_model(engagement_term=EngagementTerm(initial_months=6, then="end"))
    draft = draft_with(model)
    stored = _proposal(terms=QuoteTerms(term_months=18, renewal="renew"))
    assert quote.effective_terms(stored, draft) == QuoteTerms(term_months=18, renewal="renew")
    unstored = _proposal()
    assert quote.effective_terms(unstored, draft) == QuoteTerms(term_months=6, renewal="end")
    assert quote.effective_terms(unstored, None) == QuoteTerms()
    assert quote.effective_terms(unstored, draft_with(pricing_model())) == QuoteTerms()


def _engine_draft(terms):
    """A draft bound to an engine-basis schedule: M1's advance at the start date, M2's advance three weeks later."""
    from datetime import date

    from app.services.engagement import EngagementSchedule, Invoice, Phase

    start, mid, end = date(2026, 1, 5), date(2026, 1, 26), date(2026, 2, 16)
    phases = [Phase("M1", "M1", 16.0, 2000.0, 0.0, 3.0, start, mid), Phase("M2", "M2", 12.0, 1500.0, 3.0, 6.0, mid, end)]
    invoices = [Invoice("M1 advance", 0.0, start, 400.0, 400.0), Invoice("M1 balance", 3.0, mid, 1600.0, 2000.0),
                Invoice("M2 advance", 3.0, mid, 300.0, 2300.0), Invoice("M2 balance", 6.0, end, 1200.0, 3500.0)]
    schedule = EngagementSchedule("engine", start, 28.0, 3500.0, 4.7, 583.3, 6.0, phases, invoices, terms, None)
    draft = draft_with(pricing_model(total_budget=3500, payment_terms=None))
    return draft.model_copy(update={"engagement": {"schedule": schedule, "terms_text": ""}})


def test_engine_labor_deposit_is_the_start_advance_only():
    proposal = _proposal(quote_line(0, "Box", "physical_good", "one_time", "1", "100"), terms=QuoteTerms())
    t = quote.totals(proposal, _engine_draft(PaymentTerms(type="deposit_monthly", advance_percent=20)))
    assert t.labor_deposit == D("400.00")  # M2's advance (week 3) is not due at signing
    assert t.due_at_signing == D("400.00")
    assert quote.totals(proposal, _engine_draft(None)).labor_deposit == D("400.00")


def test_engine_labor_deposit_is_zero_on_upwork_terms():
    proposal = _proposal(quote_line(0, "Box", "physical_good", "one_time", "1", "100"), terms=QuoteTerms())
    for terms in (PaymentTerms(type="upwork_escrow", advance_percent=20), PaymentTerms(type="upwork_hourly")):
        assert quote.totals(proposal, _engine_draft(terms)).labor_deposit == D(0), terms.type


def test_engine_labor_deposit_ignores_other_rows_dated_the_start():
    """A one-working-day kickoff milestone ends on the start date, so its balance and M2's advance are dated there too
    (real builders: engine_pricing._milestone_dates and engagement.from_offer_view). Only M1's advance is due at signing."""
    from datetime import date
    from decimal import Decimal

    from app.services import engagement
    from app.services.engine_pricing import OfferView, _milestone_dates
    from app.services.engine_runs.calendar import end_date

    start = date(2026, 1, 5)
    milestones = [{"id": "M1", "hours": "2"}, {"id": "M2", "hours": "98"}]  # M1: 2% of a 10-week plan, one day
    final = end_date(start, Decimal(10))
    view = OfferView(
        run_id="r", start_date=start.isoformat(), hours={"P70": "100"}, milestones=milestones,
        milestone_dates=_milestone_dates(start, Decimal(10), milestones, frozenset(), final),
        row={"fee": "10000.00", "end_date": final.isoformat(), "resources": 1, "pace": "30",
             "milestone_amounts": {"M1": "500.00", "M2": "9500.00"},
             "invoices": [{"milestone": "M1", "advance": "100.00", "balance": "400.00"},
                          {"milestone": "M2", "advance": "1900.00", "balance": "7600.00"}]})
    schedule = engagement.from_offer_view(view, PaymentTerms(type="deposit_monthly", advance_percent=20))
    at_start = sorted(i.label for i in schedule.invoices if i.date == start)
    assert at_start == ["M1 advance", "M1 balance", "M2 advance"]  # the case: three rows dated the start
    draft = draft_with(pricing_model(total_budget=10000, payment_terms=None))
    draft = draft.model_copy(update={"engagement": {"schedule": schedule, "terms_text": ""}})
    proposal = _proposal(quote_line(0, "Box", "physical_good", "one_time", "1", "100"), terms=QuoteTerms())
    assert quote.totals(proposal, draft).labor_deposit == D("100.00")
