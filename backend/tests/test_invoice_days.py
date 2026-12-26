"""17-49: when monthly invoices go out. Every amount here is worked out by hand in the comment above its test.

The example of the plan: the work starts on Wednesday, February 10, 2027, 28 hours a week at $100, 7 weeks, 20% deposit.
Price: 28 x 100 x 7 = $19,600. Deposit: 20% = $3,920. Seven weeks are 35 working days, so the work ends on Tuesday,
March 30 (February 10 to 12 is 3 days, February 15 to March 26 is 30, March 29 and 30 make 35). A working day is
28 / 5 x 100 = $560, and with the deposit credited an invoice is 80% of its days: $448 a working day.
"""
# ruff: noqa: F811 — pytest injects imported fixtures into test arguments
from datetime import date

import pytest
from pydantic import ValidationError

from app.models import Proposal
from app.schemas.invoice_days import InvoiceDays
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate
from app.services import defaults_snapshot, engagement, settings_store
from app.services.engagement import dated, fee_rows, from_pricing_model, invoice_days_between, next_invoice_words
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.test_offers import priced  # noqa: F401
from tests.test_validity import out  # noqa: F401

START = date(2027, 2, 10)
FIRST, SAME_DAY = InvoiceDays(), InvoiceDays(rule="same_day")
FRIDAY = 4


def by_time(weeks=7, ceiling=None):
    model = PricingCostModel(billing_rate=100, recommended_weekly_hours=28, weekly_burn=2800, timeline_weeks=weeks,
                             total_hours=28 * weeks, total_budget=2800 * weeks,
                             milestones=[PricingMilestoneEstimate(milestone="M1", scope="M1", hours=28 * weeks, estimate=2800 * weeks)])
    return from_pricing_model(model, PaymentTerms(type="deposit_monthly", advance_percent=20, monthly_ceiling=ceiling))


def rows(schedule):
    return [(i.date, i.amount) for i in schedule.invoices]


def test_on_the_1st_the_first_invoice_is_the_part_of_the_month_worked() -> None:
    # March 1, for February 10 to 28: 3 + 5 + 5 = 13 working days x $448 = $5,824.
    # March 30, the day the work ends, for March 1 to 30: 20 + 2 = 22 working days x $448 = $9,856.
    # $3,920 + $5,824 + $9,856 = $19,600.
    schedule = dated(by_time(), START, FIRST)
    assert rows(schedule) == [(START, 3920.0), (date(2027, 3, 1), 5824.0), (date(2027, 3, 30), 9856.0)]
    assert schedule.invoices[-1].cumulative == schedule.total_price == 19600.0
    assert [next_invoice_words(i) for i in schedule.invoices] == [
        "February 10: $3,920.00 at the start", "March 1: $5,824.00 for February 10 to 28", "March 30: $9,856.00 for March 1 to 30"]


def test_on_the_same_day_every_month_without_a_number_is_the_day_of_the_start() -> None:
    # March 10, for February 10 to March 9: 3 + 10 + 5 + 2 = 20 working days x $448 = $8,960 (four weeks by hand).
    # March 30, for March 10 to 30: 3 + 10 + 2 = 15 working days x $448 = $6,720. $3,920 + $8,960 + $6,720 = $19,600.
    assert rows(dated(by_time(), START, SAME_DAY)) == [(START, 3920.0), (date(2027, 3, 10), 8960.0), (date(2027, 3, 30), 6720.0)]
    # On day 20: February 20 (a Saturday, and it stays one) for February 10 to 19: 8 days x $448 = $3,584.
    # March 20 for February 20 to March 19: 20 days = $8,960. March 30 for March 20 to 30: 7 days = $3,136. Sum $19,600.
    assert rows(dated(by_time(), START, InvoiceDays(rule="same_day", day=20))) == [
        (START, 3920.0), (date(2027, 2, 20), 3584.0), (date(2027, 3, 20), 8960.0), (date(2027, 3, 30), 3136.0)]


def test_by_a_repeat_as_in_a_calendar() -> None:
    # Every 2 weeks on Friday: February 12 (for the 10th and 11th: 2 days = $896), February 26, March 12 and March 26
    # (10 days each = $4,480), and March 30 for March 26, 29 and 30: 3 days = $1,344.
    # $3,920 + $896 + 3 x $4,480 + $1,344 = $19,600.
    every_2 = dated(by_time(), START, InvoiceDays(rule="repeat", every="2_weeks", weekday=FRIDAY))
    assert rows(every_2) == [(START, 3920.0), (date(2027, 2, 12), 896.0), (date(2027, 2, 26), 4480.0), (date(2027, 3, 12), 4480.0),
                             (date(2027, 3, 26), 4480.0), (date(2027, 3, 30), 1344.0)]
    assert engagement._invoice_label(every_2.invoices[1]) == "Invoice"
    # The last Friday of each month: February 26 for February 10 to 25 (3 + 5 + 4 = 12 days = $5,376), March 26 for
    # February 26 to March 25 (1 + 15 + 4 = 20 days = $8,960), March 30 for 3 days = $1,344. Sum $19,600.
    last_friday = dated(by_time(), START, InvoiceDays(rule="repeat", every="month", weekday=FRIDAY, nth=-1))
    assert rows(last_friday) == [(START, 3920.0), (date(2027, 2, 26), 5376.0), (date(2027, 3, 26), 8960.0), (date(2027, 3, 30), 1344.0)]
    assert engagement._invoice_label(last_friday.invoices[1]) == "Monthly invoice"


def test_a_proposal_from_before_the_choice_keeps_its_days_and_amounts() -> None:
    # As before: months of 4.345 weeks on the day of the start. 4.345 x $2,800 = $12,166, less 20% = $9,732.80 on
    # March 10; the rest, $19,600 - $3,920 - $9,732.80 = $5,947.20, on the day the work ends.
    assert rows(dated(by_time(), START)) == [(START, 3920.0), (date(2027, 3, 10), 9732.8), (date(2027, 3, 30), 5947.2)]
    assert dated(by_time(), START).invoices[1].first_day is None
    # Without a start date nothing moves: even months, and only a proposal with the choice says its rule in words.
    assert engagement.with_invoice_rule(by_time(), None) == by_time()
    assert engagement.with_invoice_rule(by_time(), FIRST).invoices == by_time().invoices
    assert engagement.with_invoice_rule(by_time(), FIRST).invoice_rule \
        == "Invoices go out on the 1st of each month. The first one covers only the part of the month worked."


def test_a_start_on_the_1st_has_no_part_month() -> None:
    # Monday, February 1, 2027, 7 weeks, ends Friday, March 19. March 1 for all of February: 20 days x $448 = $8,960.
    # March 19 for March 1 to 19: 15 days x $448 = $6,720. $3,920 + $8,960 + $6,720 = $19,600.
    assert rows(dated(by_time(), date(2027, 2, 1), FIRST)) == [(date(2027, 2, 1), 3920.0), (date(2027, 3, 1), 8960.0), (date(2027, 3, 19), 6720.0)]
    # A $1,020 fee from the 1st: twelve whole months, one invoice on each 1st.
    fee = fee_rows(102000, 1224000, date(2027, 2, 1), 12, FIRST)
    assert [part for _, part, *_ in fee] == [102000] * 12 and fee[-1][0] == date(2028, 1, 1) and fee[-1][3] == date(2028, 1, 31)


def test_a_monthly_item_costs_its_months_whatever_the_day() -> None:
    # $85 a user for 12 users is $1,020 a month, 12 months from February 10, 2027: $12,240.
    # At the start, for February 10 to 28: 19 of 28 days x $1,020 = $692.142..., so $692.14.
    # March 1, 2027 to January 1, 2028: eleven whole months at $1,020 = $11,220.
    # February 1, 2028, for February 1 to 9, the days that are left: $1,020 - $692.14 = $327.86.
    # $692.14 + $11,220 + $327.86 = $12,240.
    fee = fee_rows(102000, 1224000, START, 12, FIRST)
    assert fee[0] == (START, 69214, START, date(2027, 2, 28))
    assert [(when, part) for when, part, *_ in fee[1:12]] == [(date(2027 + (m > 12), (m - 1) % 12 + 1, 1), 102000) for m in range(3, 14)]
    assert fee[12] == (date(2028, 2, 1), 32786, date(2028, 2, 1), date(2028, 2, 9)) and sum(part for _, part, *_ in fee) == 1224000
    # The same day without a number is the 10th: twelve whole months, none in part.
    assert [part for _, part, *_ in fee_rows(102000, 1224000, START, 12, SAME_DAY)] == [102000] * 12
    # A quarterly item of $3,060 on the 1st: $692.14 / ... the first part is 19/28 of a month of a 3-month amount,
    # $3,060 x (19 / 28) / 3 = $692.14; then March 1, June 1 and September 1 in full; December 1 the rest, $2,367.86.
    quarterly = fee_rows(306000, 1224000, START, 12, FIRST, period=3)
    assert [(when, part) for when, part, *_ in quarterly] == [(START, 69214), (date(2027, 3, 1), 306000), (date(2027, 6, 1), 306000),
                                                             (date(2027, 9, 1), 306000), (date(2027, 12, 1), 236786)]


def test_a_fixed_monthly_fee_in_the_schedule() -> None:
    # $1,020 a month for 3 months from February 10: $3,060. At the start $692.14 (19 of 28 days); March 1 and April 1
    # $1,020 each; May 1, for May 1 to 9: $1,020 - $692.14 = $327.86. Sum $3,060.
    model = PricingCostModel(billing_rate=100, recommended_weekly_hours=10, weekly_burn=1000, timeline_weeks=13, total_hours=30.6,
                             total_budget=3060, monthly_fee=1020, term_months=3,
                             milestones=[PricingMilestoneEstimate(milestone="M1", scope="M1", hours=30.6, estimate=3060)])
    schedule = from_pricing_model(model, PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=1020, term_months=3))
    assert rows(dated(schedule, START, FIRST)) == [(START, 692.14), (date(2027, 3, 1), 1020.0), (date(2027, 4, 1), 1020.0), (date(2027, 5, 1), 327.86)]
    assert next_invoice_words(dated(schedule, START, FIRST).invoices[-1]) == "May 1: $327.86 for May 1 to 9"
    assert rows(dated(schedule, START)) == [(START, 1020.0), (date(2027, 3, 10), 1020.0), (date(2027, 4, 12), 1020.0)]  # as before


def test_the_words_of_a_fixed_monthly_fee_agree_with_its_payment_table(priced, monkeypatch) -> None:
    # $1,020 a month for 12 months from February 10, 2027, on the 1st: $692.14 at the start (19 of 28 days), eleven
    # whole months of $1,020 ($11,220), and on February 1, 2028 the rest, $1,020 - $692.14 = $327.86. Sum $12,240.
    # Pricing names twelve flat months, so the page says under its thirteen invoices why two of them are less.
    from app.schemas.proposal_writer import ProposalDraft
    from app.services import document_service, engagement_binding
    from app.services.estimates import store
    from app.services.proposal_writer_service import _render_pricing_model_markdown, _structured_payment_terms

    _http, session, proposal, _url, _line = priced
    terms = PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=1020, term_months=12)
    model = PricingCostModel(billing_rate=100, recommended_weekly_hours=10, weekly_burn=1000, timeline_weeks=52, total_hours=122.4,
                             total_budget=12240, monthly_fee=1020, term_months=12, payment_terms=terms,
                             milestones=[PricingMilestoneEstimate(milestone="M1", scope="M1", hours=122.4, estimate=12240)])
    sentence = _structured_payment_terms(terms)
    draft = ProposalDraft(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=[],
                          pricing=_render_pricing_model_markdown(model, sentence, method="subscription"), executive_summary="e",
                          adversarial_estimate_notes=[], pricing_model=model)

    def printed(days, start=START):
        defaults_snapshot.set_invoice_days(session, proposal, days)
        session.commit()
        session.refresh(proposal)
        monkeypatch.setattr(store, "start_date", lambda *_: start)
        bound = engagement_binding.bind(session, proposal, draft, charts=False)
        return bound.pricing, document_service._glance_body(proposal, bound)

    rule = "Invoices go out on the 1st of each month. The first and the last one cover only their part of the month."
    pricing, glance = printed(FIRST)
    assert sentence in pricing and "at the start of each month for 12 months" in sentence
    assert "| February 10, 2027 | Monthly invoice | $692.14 | $692.14 |" in glance
    assert "| February 1, 2028 | Monthly invoice | $327.86 | $12,240 |" in glance
    assert glance.index(rule) > glance.index("| February 1, 2028 |")
    # From February 1 there is no part month: twelve invoices of $1,020, as Pricing says, and no more words.
    pricing, glance = printed(FIRST, date(2027, 2, 1))
    assert sentence in pricing and rule not in glance and "Invoices go out" not in glance
    assert "| February 1, 2027 | Monthly invoice | $1,020 | $1,020 |" in glance
    assert "| January 1, 2028 | Monthly invoice | $1,020 | $12,240 |" in glance
    # Every 2 weeks on Friday no invoice is at the start of a month: Pricing keeps the fee and its months and promises no
    # such day, and the page says when the invoices go out. The sentence still reads as the same terms.
    # The start and 26 Fridays, February 12, 2027 to January 28, 2028, are 27 invoices: the page shows two and sums 25.
    pricing, glance = printed(InvoiceDays(rule="repeat", every="2_weeks", weekday=FRIDAY))
    assert "at the start of each month" not in pricing
    assert "will invoice a flat monthly fee of $1,020 for 12 months; invoices are due within 15 days." in pricing
    assert engagement.terms_from_pricing_text(pricing) == terms
    assert "| February 10, 2027 | Invoice |" in glance and "| … | 25 more invoices |" in glance and "| January 28, 2028 | Invoice |" in glance
    assert glance.index("Invoices go out every 2 weeks on Friday.") > glance.index("| January 28, 2028 |")


def test_the_days_of_each_rule() -> None:
    # A start on the 31st with "the same day": the last day of a shorter month.
    assert invoice_days_between(date(2027, 1, 31), date(2027, 6, 1), SAME_DAY) == [
        date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30), date(2027, 5, 31)]
    assert invoice_days_between(date(2027, 1, 15), date(2027, 4, 1), InvoiceDays(rule="same_day", day=31)) == [
        date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)]
    # The first Monday of 2027's months: February 1, March 1, April 5. The last weekday that is a Friday: February 26.
    monday = InvoiceDays(rule="repeat", every="month", weekday=0, nth=1)
    assert invoice_days_between(date(2027, 2, 1), date(2027, 4, 30), monday) == [date(2027, 3, 1), date(2027, 4, 5)]
    # Every week on Friday from a Friday starts a week later.
    weekly = InvoiceDays(rule="repeat", every="week", weekday=FRIDAY)
    assert invoice_days_between(date(2027, 2, 12), date(2027, 3, 1), weekly) == [date(2027, 2, 19), date(2027, 2, 26)]
    assert weekly.words() == "Invoices go out every week on Friday." and monday.words() == "Invoices go out on the first Monday of each month."
    with pytest.raises(ValidationError):
        InvoiceDays(rule="same_day", day=30)
    with pytest.raises(ValidationError):
        InvoiceDays(rule="repeat", every="month", weekday=0)
    assert InvoiceDays(rule="first", day=12, weekday=3) == FIRST  # only what the rule reads is kept


def test_a_ceiling_still_caps_and_a_short_plan_keeps_its_one_invoice() -> None:
    # 9 weeks, $25,200, deposit $5,040, ends Tuesday, April 13. On the 1st: March 1 for 13 days = $5,824; April 1 for
    # March's 23 days = $10,304, held at the ceiling of $8,000; April 13 for 9 days = $4,032 plus the $2,304 held = $6,336.
    assert [i.amount for i in dated(by_time(weeks=9, ceiling=8000), START, FIRST).invoices] == [5040.0, 5824.0, 8000.0, 6336.0]
    # From Monday, March 1 the same work has two invoices by the 1st ($10,304 and $9,856): the ceiling cannot hold them,
    # so the schedule keeps the even months the ceiling was checked for.
    march = date(2027, 3, 1)
    assert rows(dated(by_time(weeks=9, ceiling=8000), march, FIRST)) == rows(dated(by_time(weeks=9, ceiling=8000), march))
    # 4 weeks is less than a month of 4.345: one final invoice, as its terms say, whatever the choice.
    assert rows(dated(by_time(weeks=4), START, FIRST)) == rows(dated(by_time(weeks=4), START)) == [(START, 2240.0), (date(2027, 3, 9), 8960.0)]


def test_a_new_proposal_starts_with_the_choice_and_an_older_one_has_none(priced) -> None:
    http, session, proposal, url, _line = priced
    assert defaults_snapshot.invoice_days(proposal) is None  # made before the choice
    assert http.get(f"{url}/estimate").json()["invoice_days"] is None
    new = Proposal(client_id=proposal.client_id, title="New", organization_id=proposal.organization_id)
    defaults_snapshot.stamp_new_proposal(session, new)
    assert defaults_snapshot.invoice_days(new) == FIRST and new.defaults_snapshot["invoice_days"] == {"rule": "first"}
    # A redraft takes today's defaults and keeps the proposal's own choice; an older one still has none.
    assert defaults_snapshot._showing({"format": 1}, new.defaults_snapshot)["invoice_days"] == {"rule": "first"}
    assert "invoice_days" not in defaults_snapshot._showing({"format": 1, "invoice_days": {"rule": "first"}}, {"format": 1})
    assert "invoice_days" not in defaults_snapshot.current_defaults(session, proposal.organization_id).model_dump(mode="json")
    # The workspace's choice is left out of the stored settings while nobody made one.
    assert settings_store.LATER["commercial"]["invoice_days"] is None

    saved = http.put(f"{url}/estimate/invoice-days", json={"invoice_days": {"rule": "same_day", "day": 15}})
    assert saved.status_code == 200 and saved.json()["invoice_days"]["day"] == 15
    session.refresh(proposal)
    assert defaults_snapshot.invoice_days(proposal) == InvoiceDays(rule="same_day", day=15)
    assert "invoice_days" not in http.get(url).json().get("defaults_snapshot", {})
    assert http.put(f"{url}/estimate/invoice-days", json={"invoice_days": {"rule": "same_day", "day": 30}}).status_code == 422


def test_the_price_step_reads_the_invoices_of_the_choice(priced, monkeypatch) -> None:
    # The example again, as the Price step says it: $3,920 at the start, $5,824 on March 1, $9,856 on March 30.
    from types import SimpleNamespace

    from app.services.estimates import choice, store

    _http, session, proposal, _url, _line = priced
    model = PricingCostModel(billing_rate=100, recommended_weekly_hours=28, weekly_burn=2800, timeline_weeks=7, total_hours=196,
                             total_budget=19600, milestones=[PricingMilestoneEstimate(milestone="M1", scope="M1", hours=196, estimate=19600)])
    draft = SimpleNamespace(pricing_model=model, engine_run_id=None, pricing="")
    monkeypatch.setattr(engagement, "resolve_schedule_terms", lambda *_: PaymentTerms(type="deposit_monthly", advance_percent=20))
    assert choice._invoices(session, proposal, draft) == ([], None)  # a proposal from before the choice
    defaults_snapshot.set_invoice_days(session, proposal, FIRST)
    session.commit()
    session.refresh(proposal)
    rule = "Invoices go out on the 1st of each month. The first one covers only the part of the month worked."
    assert choice._invoices(session, proposal, draft) == ([], rule)  # no start date yet
    monkeypatch.setattr(store, "start_date", lambda *_: START)
    assert choice._invoices(session, proposal, draft) == (
        ["February 10: $3,920.00 at the start", "March 1: $5,824.00 for February 10 to 28", "March 30: $9,856.00 for March 1 to 30"], rule)


def test_a_proposal_marked_sent_meanwhile_keeps_its_invoice_days(priced) -> None:
    """The save decides on the stored row, not on the copy the request read first."""
    from app.services.estimates import choice

    _http, session, proposal, _url, _line = priced
    stale = Proposal(id=proposal.id, client_id=proposal.client_id, title=proposal.title, organization_id=proposal.organization_id,
                     status="draft")  # what a request read before somebody else marked the proposal sent
    proposal.status = "sent"
    session.add(proposal)
    session.commit()
    with pytest.raises(choice.Refused):
        choice.save_invoice_days(session, stale, InvoiceDays(rule="same_day", day=15))
    session.refresh(proposal)
    assert defaults_snapshot.invoice_days(proposal) is None
