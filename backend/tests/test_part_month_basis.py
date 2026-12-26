"""17-49, the owner's follow-up: how a part month is charged. Work by the hour by working days and a monthly fee or
item by calendar days stay the defaults; each can be set the other way, so all four combinations are possible. Every
amount here is worked out by hand in the comment above its test; the defaults are those of tests/test_invoice_days.py.

The example of the plan: the work starts on Wednesday, February 10, 2027, 28 hours a week at $100, 7 weeks, 20% deposit.
Price $19,600, deposit $3,920, and the work ends on Tuesday, March 30.
"""
# ruff: noqa: F811 — pytest injects imported fixtures into test arguments
from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.schemas.invoice_days import InvoiceDays
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate
from app.services import defaults_snapshot, engagement
from app.services.engagement import dated, fee_rows
from tests.test_invoice_days import FIRST, START, by_time, rows
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.test_offers import priced  # noqa: F401
from tests.test_validity import out  # noqa: F401

TIME_BY_CALENDAR = InvoiceDays(time_by="calendar_days")
FEE_BY_WORKING = InvoiceDays(fee_by="working_days")
BOTH = InvoiceDays(time_by="calendar_days", fee_by="working_days")


def test_work_by_the_hour_by_calendar_days_on_the_1st() -> None:
    # February 10 to 28 is 19 days and March 1 to 30 is 30 days: 49 days, so a day is $19,600 / 49 = $400.
    # March 1, for February 10 to 28: 19 x $400 = $7,600, less the 20% deposit credited = $6,080.
    # March 30, the day the work ends, for March 1 to 30: 30 x $400 = $12,000, less 20% = $9,600.
    # $3,920 + $6,080 + $9,600 = $19,600.
    schedule = dated(by_time(), START, TIME_BY_CALENDAR)
    assert rows(schedule) == [(START, 3920.0), (date(2027, 3, 1), 6080.0), (date(2027, 3, 30), 9600.0)]
    assert schedule.invoices[-1].cumulative == schedule.total_price == 19600.0
    assert (schedule.invoices[1].first_day, schedule.invoices[1].last_day) == (START, date(2027, 2, 28))
    # The fee's own setting does not touch work by the hour: by working days, as before ($5,824 and $9,856).
    assert rows(dated(by_time(), START, FEE_BY_WORKING)) == rows(dated(by_time(), START, FIRST)) \
        == [(START, 3920.0), (date(2027, 3, 1), 5824.0), (date(2027, 3, 30), 9856.0)]
    assert rows(dated(by_time(), START, BOTH)) == rows(schedule)


def test_a_monthly_fee_by_working_days() -> None:
    # $1,020 a month for 12 months from February 10, 2027: $12,240. February 2027 has 20 working days (it starts on a
    # Monday and has four whole weeks); February 10 to 28 has 3 + 5 + 5 = 13 of them.
    # At the start, for February 10 to 28: 13 / 20 x $1,020 = $663.00.
    # March 1, 2027 to January 1, 2028: eleven whole months at $1,020 = $11,220.
    # February 1, 2028, for February 1 to 9, the days that are left: $1,020 - $663 = $357.00.
    # $663 + $11,220 + $357 = $12,240.
    fee = fee_rows(102000, 1224000, START, 12, FEE_BY_WORKING)
    assert fee[0] == (START, 66300, START, date(2027, 2, 28))
    assert [(when, part) for when, part, *_ in fee[1:12]] == [(date(2027 + (m > 12), (m - 1) % 12 + 1, 1), 102000) for m in range(3, 14)]
    assert fee[12] == (date(2028, 2, 1), 35700, date(2028, 2, 1), date(2028, 2, 9)) and sum(part for _, part, *_ in fee) == 1224000
    assert fee_rows(102000, 1224000, START, 12, BOTH) == fee
    # The setting of work by the hour does not touch the fee: by calendar days, as before ($692.14 and $327.86).
    assert [part for _, part, *_ in fee_rows(102000, 1224000, START, 12, TIME_BY_CALENDAR)] \
        == [part for _, part, *_ in fee_rows(102000, 1224000, START, 12, FIRST)] == [69214] + [102000] * 11 + [32786]
    # In the schedule of a fixed fee, 3 months: $663 at the start, March 1 and April 1 in full, May 1 the rest, $357.
    model = PricingCostModel(billing_rate=100, recommended_weekly_hours=10, weekly_burn=1000, timeline_weeks=13, total_hours=30.6,
                             total_budget=3060, monthly_fee=1020, term_months=3,
                             milestones=[PricingMilestoneEstimate(milestone="M1", scope="M1", hours=30.6, estimate=3060)])
    schedule = engagement.from_pricing_model(model, PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=1020, term_months=3))
    assert rows(dated(schedule, START, FEE_BY_WORKING)) == [(START, 663.0), (date(2027, 3, 1), 1020.0), (date(2027, 4, 1), 1020.0), (date(2027, 5, 1), 357.0)]


def test_the_default_is_left_out_and_named_nowhere() -> None:
    # Both defaults, typed out, are the choice as it was before this setting: stored the same, to the cent the same.
    typed = InvoiceDays(time_by="working_days", fee_by="calendar_days")
    assert typed == FIRST == InvoiceDays.model_validate({"rule": "first"}) and typed.model_dump(mode="json", exclude_none=True) == {"rule": "first"}
    assert BOTH.model_dump(mode="json", exclude_none=True) == {"rule": "first", "time_by": "calendar_days", "fee_by": "working_days"}
    with pytest.raises(ValidationError):
        InvoiceDays(time_by="weeks")
    # The rule sentence names the days only where they are not the default, and only those of what the page bills.
    usual = "Invoices go out on the 1st of each month. The first one covers only the part of the month worked."
    assert FIRST.words() == FEE_BY_WORKING.words() == usual
    assert TIME_BY_CALENDAR.words() == usual[:-1] + ", by calendar days."
    assert engagement.with_invoice_rule(by_time(), TIME_BY_CALENDAR).invoice_rule == usual[:-1] + ", by calendar days."
    fee = "Invoices go out on the 1st of each month. The first and the last one cover only their part of the month."
    assert FIRST.words(fee=True) == TIME_BY_CALENDAR.words(fee=True) == fee and BOTH.words(fee=True) == fee[:-1] + ", by working days."
    assert InvoiceDays(rule="same_day", day=15, time_by="calendar_days").words() \
        == "Invoices go out on day 15 of each month. A first period that is not a whole month is charged by its calendar days."
    assert InvoiceDays(rule="repeat", every="2_weeks", weekday=4, fee_by="working_days").words(fee=True) \
        == "Invoices go out every 2 weeks on Friday. A part month is charged by working days."


def test_stored_with_the_invoice_days_and_an_older_proposal_is_unchanged(priced, monkeypatch) -> None:
    from app.services.estimates import choice, store

    http, session, proposal, url, _line = priced
    # A proposal from before the choice has none, and keeps its even months: $9,732.80 on March 10, the rest on March 30.
    assert defaults_snapshot.invoice_days(proposal) is None
    assert rows(dated(by_time(), START)) == [(START, 3920.0), (date(2027, 3, 10), 9732.8), (date(2027, 3, 30), 5947.2)]
    saved = http.put(f"{url}/estimate/invoice-days", json={"invoice_days": {"rule": "first", "time_by": "calendar_days"}})
    assert saved.status_code == 200 and saved.json()["invoice_days"]["time_by"] == "calendar_days"
    session.refresh(proposal)
    assert proposal.defaults_snapshot["invoice_days"] == {"rule": "first", "time_by": "calendar_days"}
    assert http.put(f"{url}/estimate/invoice-days", json={"invoice_days": {"rule": "first", "fee_by": "weeks"}}).status_code == 422
    # The Price step names the days once, on the first invoice with days of its own: the example by calendar days.
    model = PricingCostModel(billing_rate=100, recommended_weekly_hours=28, weekly_burn=2800, timeline_weeks=7, total_hours=196,
                             total_budget=19600, milestones=[PricingMilestoneEstimate(milestone="M1", scope="M1", hours=196, estimate=19600)])
    draft = SimpleNamespace(pricing_model=model, engine_run_id=None, pricing="")
    monkeypatch.setattr(engagement, "resolve_schedule_terms", lambda *_: PaymentTerms(type="deposit_monthly", advance_percent=20))
    monkeypatch.setattr(store, "start_date", lambda *_: START)
    assert choice._invoices(session, proposal, draft) == (
        ["February 10: $3,920.00 at the start", "March 1: $6,080.00 for February 10 to 28, by calendar days", "March 30: $9,600.00 for March 1 to 30"],
        "Invoices go out on the 1st of each month. The first one covers only the part of the month worked, by calendar days.")
    # Back to the default: left out of what is stored, and the lines say no days. A sent proposal is locked.
    assert http.put(f"{url}/estimate/invoice-days", json={"invoice_days": {"rule": "first", "time_by": "working_days"}}).status_code == 200
    session.refresh(proposal)
    assert proposal.defaults_snapshot["invoice_days"] == {"rule": "first"}
    assert choice._invoices(session, proposal, draft)[0][1] == "March 1: $5,824.00 for February 10 to 28"
    proposal.status = "sent"
    session.add(proposal)
    session.commit()
    with pytest.raises(choice.Refused):
        choice.save_invoice_days(session, proposal, TIME_BY_CALENDAR)
    session.refresh(proposal)
    assert defaults_snapshot.invoice_days(proposal) == FIRST
