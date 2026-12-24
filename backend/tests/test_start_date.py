"""17-15 step 4: a typed start date prints real dates; without one weeks stay. A simple glance page for typed prices."""
import json
from datetime import date, timedelta

import pytest

import app.services.document_service as docs
from app.schemas.estimates import PriceChoice
from app.schemas.payment_terms import PaymentTerms
from app.schemas.quote import LineOffer
from app.services import engagement, engagement_binding, shows
from app.services.engagement import GLANCE_HEADING
from app.services.engine_pricing import engine_offer_view
from app.services.engine_pricing_render import day, key_dates
from app.services.engine_runs.calendar import working_weeks
from app.services.estimates import choice, store
from tests.settings_fixtures import ACME, http, make_proposal, owner_client, signed_in  # noqa: F401
from tests.quote_fixtures import quote_line
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.test_plan_pace import plan
from tests.test_prices_hidden_documents import items
from tests.test_prices_hidden_writer import workspace, write, writer  # noqa: F401
from tests.test_shows import show
from tests.test_story_point_offer import adopt_story_run
from tests.test_typed_prices import job, types  # noqa: F401


def a_monday() -> date:
    today = date.today() + timedelta(days=30)
    return today + timedelta(days=(7 - today.weekday()) % 7)


def test_a_plan_prints_weeks_until_a_person_types_a_start(offered, fake_render) -> None:  # noqa: F811
    session, proposal, *_ = offered
    adopt_story_run(session, proposal)
    show(session, proposal, ["timeline"])
    before = engine_offer_view(session, proposal)
    assert before.weeks_only and "Week" in key_dates(before) and day(before.start_date) not in key_dates(before)

    start = a_monday()
    read = choice.save_start_date(session, proposal, start)
    assert (read.start_date, read.start_refused) == (start, None)
    after = engine_offer_view(session, proposal)
    assert not after.weeks_only and after.start_date == start.isoformat()
    for old, new in zip([before.row, *before.milestone_dates], [after.row, *after.milestone_dates]):
        assert working_weeks(date.fromisoformat(before.start_date), date.fromisoformat(old["end_date"])) \
            == working_weeks(start, date.fromisoformat(new["end_date"]))  # the same work, from another day
    assert after.row["fee"] == before.row["fee"] and after.hours == before.hours
    html = docs.render_preview_html(session, proposal.id)
    assert day(start.isoformat()) in html and day(after.row["end_date"]) in html

    choice.save_start_date(session, proposal, None)
    assert engine_offer_view(session, proposal) == before


def test_the_writers_plan_gets_dates_and_keeps_its_money() -> None:
    model, start = plan(), date(2027, 1, 4)
    weeks = engagement.from_pricing_model(model, None)
    dated = engagement.dated(weeks, start)
    assert [p.end_date for p in dated.phases] == [date(2027, 1, 8), date(2027, 1, 22)]
    assert (dated.total_price, dated.timeline_weeks) == (weeks.total_price, weeks.timeline_weeks)
    text = "| Estimated timeline | 3 weeks |\n| Assumed start | Mon Jan 11 (to be confirmed) |\n| Pace | 10 |"
    assert engagement.with_dates(text, weeks) == text
    assert engagement.with_dates(text, dated) == ("| Estimated timeline | 3 weeks |\n| Start | January 4, 2027 |\n"
                                                  "| Estimated completion | January 22, 2027 |\n| Pace | 10 |")


def test_a_monthly_invoice_falls_on_the_same_day_of_each_month() -> None:
    def dates(terms, start, **over):
        schedule = engagement.dated(engagement.from_pricing_model(plan(**over), terms), start)
        assert [i.date for i in schedule.invoices] == sorted(i.date for i in schedule.invoices)
        return [f"{i.date:%b %-d}" for i in schedule.invoices]

    half_year = dict(hours=(30, 30), ends=(13, 26))
    fee = PaymentTerms(type="monthly_fee", monthly_amount=1000, term_months=6, advance_percent=0)
    assert dates(fee, date(2027, 1, 4), **half_year) == ["Jan 4", "Feb 4", "Mar 4", "Apr 5", "May 4", "Jun 4"]  # April 4 is a Sunday
    assert dates(fee, date(2026, 12, 31), **half_year) == ["Dec 31", "Feb 1", "Mar 1", "Mar 31", "Apr 30", "May 31"]
    deposit = PaymentTerms(type="deposit_monthly", advance_percent=20)
    assert dates(deposit, date(2027, 1, 4), **half_year) == ["Jan 4", "Feb 4", "Mar 4", "Apr 5", "May 4", "Jun 4", "Jul 2"]
    # Nine weeks end on Friday September 3, before the second month does: that invoice does not come after the final one.
    assert dates(deposit, date(2027, 7, 5), hours=(30, 30), ends=(4, 9)) == ["Jul 5", "Aug 5", "Sep 3", "Sep 3"]


def test_a_faster_option_from_another_start_is_left_out(writer, workspace) -> None:  # noqa: F811
    session, proposal, *_ = writer
    workspace(150)
    start = a_monday()

    def pricing():
        return engagement_binding.bind(session, proposal, docs.latest_proposal_draft(session, proposal.id), charts=False).pricing

    choice.save_start_date(session, proposal, start)
    write(session, proposal, pricing_method="t_and_m", weekly_hours=10, target_date=start + timedelta(days=18))
    show(session, proposal, ["timeline"])
    assert f"| Start | {day(start.isoformat())} |" in pricing() and "| Faster option |" in pricing()  # worked out from this day
    later = start + timedelta(days=56)
    choice.save_start_date(session, proposal, later)
    assert f"| Start | {day(later.isoformat())} |" in pricing() and "| Faster option |" not in pricing()


def test_the_start_date_stays_with_every_other_answer(job, types) -> None:  # noqa: F811
    session, proposal, *_ = job
    start = a_monday()
    choice.save_start_date(session, proposal, start)
    assert store.types_prices(proposal, session)  # it follows its workspace, as before
    choice.choose(session, proposal, PriceChoice(way="hourly", rate=120))
    assert store.start_date(session, proposal) == start


def test_a_past_day_and_a_sent_proposal_are_refused(job) -> None:  # noqa: F811
    session, proposal, *_ = job
    with pytest.raises(choice.Refused, match="Choose today or a later day"):
        choice.save_start_date(session, proposal, date.today() - timedelta(days=7))
    proposal.status = "sent"
    session.add(proposal); session.commit()
    with pytest.raises(choice.Refused):
        choice.save_start_date(session, proposal, a_monday())


def test_typed_prices_get_a_simple_glance_page(job) -> None:  # noqa: F811
    session, proposal, _, _out = job
    proposal.include_glance = True
    session.commit()
    write(session, proposal)
    show(session, proposal, [])
    assert shows.read(session, proposal).glance_reason == shows.NO_PRICES
    assert docs.render_preview_html(session, proposal.id).count(GLANCE_HEADING) == 0
    session.add_all(items(proposal))  # $500 a month, a free workshop, a $1,000 firewall
    session.commit()
    session.refresh(proposal)
    choice.save_start_date(session, proposal, a_monday())
    assert shows.read(session, proposal).glance_reason is None
    draft = docs.latest_proposal_draft(session, proposal.id)
    page = docs._glance_body(proposal, engagement_binding.bind(session, proposal, draft, charts=False))
    assert "$500.00 a month" in page and "$1,000.00" in page and "| Due at signing | $200.00 |" in page  # 20% of the firewall, as in Pricing
    assert f"Work starts on {day(a_monday().isoformat())}." in page and "$150" not in page
    assert docs.render_preview_html(session, proposal.id).count(GLANCE_HEADING) >= 2  # the contents list and the page
    proposal.include_glance = False
    session.commit()
    assert docs.render_preview_html(session, proposal.id).count(GLANCE_HEADING) == 0


@pytest.fixture
def listed(job):  # noqa: F811
    """A written proposal with typed prices, a workshop at $0.00 and the at-a-glance page."""
    session, proposal, _, out = job
    proposal.include_glance = True
    session.commit()
    write(session, proposal)
    show(session, proposal, [])
    session.add_all(items(proposal, percent=20))
    session.commit()
    session.refresh(proposal)
    return session, proposal, out


def test_an_item_at_zero_does_not_stop_the_export(listed) -> None:
    session, proposal, out = listed
    assert docs.generate_docx(session, proposal.id, output_dir=out)
    page = docs.generate_markdown(session, proposal.id, output_dir=out)  # without force: a finding would refuse it
    text = next(out.rglob(page.filename)).read_text(encoding="utf-8")
    assert "| Kickoff workshop | $0.00 |" in text.split(f"# {GLANCE_HEADING}")[1]


def test_the_glance_page_and_pricing_agree_once_the_regular_price_is_accepted(listed) -> None:
    session, proposal, _ = listed
    free = quote_line(3, "Training day", "one_time_fee", "one_time", "1", "800.00", proposal_id=proposal.id)
    free.offer_json = LineOffer(kind="free", label="Free training", show_value=True).model_dump_json()
    session.add(free)
    session.commit()
    session.refresh(proposal)

    def page():
        draft = docs.latest_proposal_draft(session, proposal.id)
        return docs._glance_body(proposal, engagement_binding.bind(session, proposal, draft, charts=False))

    assert "| Training day | Free |" in page()
    proposal.status = "accepted"
    proposal.acceptance_json = json.dumps({"accepted_on": date.today().isoformat(), "price": "regular"})
    session.commit()
    session.refresh(proposal)
    assert "| Training day | $800.00 |" in page() and "| Products and one-time fees | $1,800.00 |" in page()


def test_the_route(owner_client, db_session) -> None:  # noqa: F811
    proposal = make_proposal(db_session, ACME)
    url = f"/api/v1/proposals/{proposal.id}/estimate"
    saved = owner_client.put(f"{url}/start", json={"start_date": a_monday().isoformat()})
    assert saved.status_code == 200 and saved.json()["start_date"] == a_monday().isoformat(), saved.text
    assert owner_client.put(f"{url}/start", json={"start_date": None}).json()["start_date"] is None
    assert owner_client.put(f"{url}/start", json={"start_date": "2020-01-01"}).status_code == 422
