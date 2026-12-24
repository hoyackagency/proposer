"""An estimate made with a method on a proposal: its price reaches the draft, and stays there (17-14 steps 2 to 4)."""
from datetime import date, timedelta

import pytest

from app.schemas.estimates import MethodEstimateWrite, PriceChoice
from app.schemas.offers import ProposalOfferWrite
from app.services import offers
from app.services.engine_pricing_render import day
from app.services.estimates import choice, methods, store
from app.services.quote import quote_markdown
from app.services.quote_view import bound_latest_draft, read_quote
from tests.settings_fixtures import http, owner_client, signed_in  # noqa: F401
from tests.test_prices_hidden_documents import exported
from tests.test_prices_hidden_writer import regenerate, workspace, write, writer  # noqa: F401
from tests.test_typed_prices import hourly, job, types  # noqa: F401


def body(points=(5, 15, 10), ai=None, show=False, each="4", **more):
    kinds = ("Design", "Build", "Testing")
    return MethodEstimateWrite.model_validate({
        "method": {"key": "story_points", "name": "Story points", "based_on": "story_points", "ai": ai,
                   "lines": [{"key": "point", "name": "Hours per point", "value": each}], **more},
        "items": [{"key": f"T{n}", "name": kind, "line": "point", "quantity": p, "kind": kind}
                  for n, (kind, p) in enumerate(zip(kinds, points), 1)], "show_comparison": show})


def draft_of(session, proposal):
    from app.services.document_service import latest_proposal_draft

    return latest_proposal_draft(session, proposal.id)


def test_a_used_estimate_is_the_price_and_a_changed_point_moves_it(hourly):  # noqa: F811
    session, proposal = hourly
    methods.use(session, proposal, body())
    model = draft_of(session, proposal).pricing_model
    assert (model.total_hours, model.billing_rate, model.total_budget) == (120, 150, 18000)
    assert [m.milestone for m in model.milestones] == ["Design", "Build", "Testing"]
    methods.use(session, proposal, body(points=(8, 15, 10)))
    model = draft_of(session, proposal).pricing_model
    assert (model.total_hours, model.total_budget) == (132, 19800) and sum(m.estimate for m in model.milestones) == 19800
    assert store.newest_price(session, proposal.id).total_project_budget == 19800
    assert "18,000" not in draft_of(session, proposal).pricing


def test_a_new_write_and_regenerated_pricing_keep_the_estimate(hourly):  # noqa: F811
    session, proposal = hourly
    methods.use(session, proposal, body())
    write(session, proposal)
    assert draft_of(session, proposal).pricing_model.total_budget == 18000
    regenerate(session, proposal, "pricing")
    assert draft_of(session, proposal).pricing_model.total_budget == 18000


def test_ai_lowers_an_hourly_price_and_shows_both_only_when_ticked(hourly):  # noqa: F811
    session, proposal = hourly
    ai = {"times": 3, "kinds": ["Design", "Build"]}
    methods.use(session, proposal, body(ai=ai))
    draft = draft_of(session, proposal)
    assert (draft.pricing_model.total_hours, draft.pricing_model.total_budget) == (66.7, 10005)
    assert "Without AI" not in draft.pricing
    methods.use(session, proposal, body(ai=ai, show=True))
    text = draft_of(session, proposal).pricing
    assert "| Hours | 120.0 | 66.7 |" in text and "| Price | $18,000.00 | $10,005.00 |" in text
    assert "saving" not in text.lower() and "discount" not in text.lower()


def test_a_fixed_price_stays_when_ai_is_faster(hourly):  # noqa: F811
    session, proposal = hourly
    methods.use(session, proposal, body(ai={"times": 3, "kinds": ["Design", "Build"]}))
    model = methods.pricing_model(session, proposal, "fixed_price")
    assert (model.total_hours, model.total_budget) == (66.7, 18000)


def test_hidden_prices_keep_the_hours_and_a_new_rate_waits_for_pricing(hourly):  # noqa: F811
    session, proposal = hourly
    methods.use(session, proposal, body())
    choice.choose(session, proposal, PriceChoice(way="hourly", rate=200))
    assert draft_of(session, proposal).pricing_model.total_budget == 18000
    regenerate(session, proposal, "pricing")
    assert draft_of(session, proposal).pricing_model.total_budget == 24000
    choice.choose(session, proposal, PriceChoice(way="hidden"))
    regenerate(session, proposal, "pricing")
    model = draft_of(session, proposal).pricing_model
    assert (model.total_hours, model.total_budget, model.prices_hidden) == (120, 0, True)


@pytest.mark.parametrize("points, ai, hours, weeks", [
    ((4, 6, 4), None, 56, 2), ((5, 15, 10), {"times": 3, "kinds": ["Design", "Build"]}, 66.7, 3), ((5, 15, 10), None, 120, 4)])
def test_a_started_week_counts_as_a_week(hourly, points, ai, hours, weeks):  # noqa: F811
    session, proposal = hourly
    methods.use(session, proposal, body(points=points, ai=ai))
    model = draft_of(session, proposal).pricing_model
    assert (model.total_hours, model.timeline_weeks) == (hours, weeks)  # at 30 hours a week


@pytest.mark.parametrize("level", ["client", "proposal"])
def test_a_rate_of_0_hides_the_price_of_a_used_estimate(hourly, level):  # noqa: F811
    from app.models import Client

    session, proposal = hourly
    methods.use(session, proposal, body(ai={"times": 3, "kinds": ["Design", "Build"]}, show=True))
    if level == "client":
        session.get(Client, proposal.client_id).billing_rate = 0
    else:
        proposal.billing_rate_override = 0
    session.commit()
    for again in (lambda: regenerate(session, proposal, "pricing"), lambda: write(session, proposal)):
        again()
        draft = draft_of(session, proposal)
        model = draft.pricing_model
        assert (model.total_hours, model.total_budget, model.prices_hidden) == (66.7, 0, True)
        assert "$" not in draft.pricing and "| Hours | 120.0 | 66.7 |" in draft.pricing


def test_typed_prices_and_stopping_leave_the_estimate(hourly):  # noqa: F811
    session, proposal = hourly
    methods.use(session, proposal, body())
    methods.stop(session, proposal)
    assert methods.used(session, proposal) is None
    methods.use(session, proposal, body())
    choice.choose(session, proposal, PriceChoice(way="typed"))
    assert methods.used(session, proposal) is None and draft_of(session, proposal).pricing_model.total_hours == 0


def test_missing_numbers_and_priced_sizes_are_refused(hourly):  # noqa: F811
    session, proposal = hourly
    with pytest.raises(choice.Refused, match="1 number is missing: Hours per point"):
        methods.use(session, proposal, body(each=None))
    with pytest.raises(choice.Refused, match="price of their own"):
        methods.use(session, proposal, body(gives="price"))
    assert store.newest(session, proposal.id) == {}


def test_a_workspace_saves_its_own_method_as_the_next_version(owner_client):  # noqa: F811
    ready = owner_client.get("/api/v1/settings/estimation/ready").json()
    assert [m["key"] for m in ready] == ["story_points", "tshirt", "stages", "counted", "fixed_time"]
    assert float(ready[0]["lines"][0]["value"]) == 4 and all(m["ai"] is None for m in ready)

    def save(method, default):
        read = owner_client.get("/api/v1/settings").json()
        return owner_client.patch("/api/v1/settings/estimation", json={"default": default, "methods": [method]},
                                  headers={"If-Match": str(read["version"])})

    mine = {**ready[0], "source": "judgment"}
    assert save(mine, "story_points").status_code == 200
    mine["lines"][0]["value"] = "6"
    assert save(mine, "story_points").status_code == 200
    kept = owner_client.get("/api/v1/settings").json()["settings"]["estimation"]
    assert kept["default"] == "story_points" and kept["methods"][0]["version"] == 2
    assert float(kept["methods"][0]["lines"][0]["value"]) == 6
    assert save(mine, "nothing").status_code == 422


@pytest.mark.parametrize("pricing_method, total", [("t_and_m", 10005), ("fixed_price", 18000)])
def test_the_quote_shows_the_price_of_the_estimate(hourly, pricing_method, total):  # noqa: F811
    from app.services.quote_view import read_quote

    session, proposal = hourly
    proposal.pricing_method = pricing_method
    session.commit()
    methods.use(session, proposal, body(ai={"times": 3, "kinds": ["Design", "Build"], "check_hours": 0}, show=True))
    draft, quote = draft_of(session, proposal), read_quote(session, proposal)
    assert draft.pricing_model.total_budget == total
    amounts = {float(value) for value in (getattr(quote.totals, name) for name in type(quote.totals).model_fields) if isinstance(value, (int, float, str)) and str(value).replace(".", "", 1).isdigit()}
    assert total in amounts, (amounts, [(line.name, line.quantity, line.unit_price) for line in quote.lines])
    assert f"${total:,.2f} |" in draft.pricing


def test_the_writer_is_told_the_hours_of_the_used_estimate(hourly, job):  # noqa: F811
    session, proposal = hourly
    prompts = job[2]
    assert "The size of this work is settled" not in str(prompts)
    methods.use(session, proposal, body())
    write(session, proposal)
    assert "The size of this work is settled: 120 hours in all" in str(prompts)


def test_an_offer_on_a_used_estimate_says_the_same_everywhere_and_stays_hidden_at_a_rate_of_0(hourly, job):  # noqa: F811
    """$18,000 from the estimate less 10%: the quote, the text and the files agree. Without a rate nothing is named."""
    session, proposal = hourly
    methods.use(session, proposal, body())
    offers.set_project_offer(session, proposal, bound_latest_draft(session, proposal),
                             ProposalOfferWrite(discount={"value": "10"}), "Dana Lee")
    read = read_quote(session, proposal)
    assert (read.totals.labor_total, read.offers.totals.labor_total, read.offers.project_saving) == (18000, 16200, 1800)
    assert read.offers.problem is None
    for text in exported(session, proposal, job[3]).values():
        assert all(amount in text for amount in ("$18,000.00", "$16,200.00", "$1,800.00"))
    choice.choose(session, proposal, PriceChoice(way="hidden"))
    regenerate(session, proposal, "pricing")
    draft, read = bound_latest_draft(session, proposal), read_quote(session, proposal)
    assert read.prices_hidden and read.offers.problem_code == "offer_not_showable" and read.offers.project_saving == 0
    assert draft.pricing_model.total_hours == 120 and "$" not in draft.pricing + quote_markdown(proposal, draft)
    with pytest.raises(offers.OfferRefused):
        exported(session, proposal, job[3])


def test_a_fixed_price_with_ai_shows_no_rate_that_does_not_multiply(hourly):  # noqa: F811
    from app.services.quote import labor_lines

    session, proposal = hourly
    proposal.pricing_method = "fixed_price"
    session.commit()
    methods.use(session, proposal, body())
    plain = draft_of(session, proposal)
    assert "| Blended billing rate | $150/hr |" in plain.pricing and labor_lines(plain)[0].unit == "hour"
    methods.use(session, proposal, body(ai={"times": 3, "kinds": ["Design", "Build"]}))
    draft = draft_of(session, proposal)
    assert "| Fixed price | $18,000 |" in draft.pricing and "/hr" not in draft.pricing and "$150" not in draft.pricing
    page = methods.read(session, proposal)  # the page's table says what the quote says, in both columns
    assert (page.without_ai.price, page.with_ai.price) == (18000, 18000) and page.with_ai.hours < page.without_ai.hours
    lines = labor_lines(draft)
    assert sum(line.amount for line in lines) == 18000
    assert all(line.quantity * line.unit_price == line.amount and line.unit == "project" for line in lines)


def test_stopping_an_estimate_goes_back_to_typed_prices_where_the_workspace_types_them(hourly, types):  # noqa: F811
    session, proposal = hourly
    types(True)
    choice.choose(session, proposal, PriceChoice(way="hourly", rate=150))
    methods.use(session, proposal, body())
    assert draft_of(session, proposal).pricing_model.total_budget == 18000
    methods.stop(session, proposal)
    now = choice.read(session, proposal)
    assert (now.way, now.level, now.regenerate) == ("typed", "workspace", False)
    assert draft_of(session, proposal).pricing_model.prices_typed and proposal.billing_rate_override is None


def test_stopping_a_method_brings_back_the_hours_and_price_from_before_it(hourly):  # noqa: F811
    session, proposal = hourly
    before = draft_of(session, proposal)
    methods.use(session, proposal, body())
    methods.use(session, proposal, body(points=(1, 1, 1)))
    methods.stop(session, proposal)
    after = draft_of(session, proposal)
    assert [(m.milestone, m.hours, m.estimate) for m in after.pricing_model.milestones] == [
        (m.milestone, m.hours, m.estimate) for m in before.pricing_model.milestones]
    assert after.pricing_model.total_budget == before.pricing_model.total_budget and methods.used(session, proposal) is None


def test_stopping_a_method_keeps_the_start_date_a_person_typed(hourly):  # noqa: F811
    session, proposal = hourly
    before, start = draft_of(session, proposal).pricing_model, date.today() + timedelta(days=30)
    methods.use(session, proposal, body())
    choice.save_start_date(session, proposal, start)
    assert methods.used(session, proposal) is not None, "a date changes nothing about the estimate"
    methods.stop(session, proposal)
    model = draft_of(session, proposal).pricing_model
    assert (model.total_hours, model.total_budget) == (before.total_hours, before.total_budget) and methods.used(session, proposal) is None
    assert store.start_date(session, proposal) == start
    assert f"| Start | {day(start.isoformat())} |" in bound_latest_draft(session, proposal).pricing


@pytest.mark.parametrize("again", ["write", "section"])
def test_stopping_a_method_keeps_the_price_of_now_where_the_text_was_written_during_it(hourly, again):  # noqa: F811
    session, proposal = hourly
    methods.use(session, proposal, body())
    write(session, proposal) if again == "write" else regenerate(session, proposal, "executive_summary")
    methods.use(session, proposal, body(points=(50, 150, 100)))
    methods.stop(session, proposal)
    model = draft_of(session, proposal).pricing_model
    assert (model.total_hours, model.total_budget) == (1200, 180000), "not the method's earlier 120 hours"
    assert store.newest_price(session, proposal.id).total_project_budget == 180000 and methods.used(session, proposal) is None


@pytest.mark.parametrize("pricing_method, price", [("t_and_m", 10305), ("fixed_price", 18000)])
def test_checking_the_work_of_ai_is_no_milestone_and_no_scope_repeats_a_name(hourly, pricing_method, price):  # noqa: F811
    session, proposal = hourly
    proposal.pricing_method = pricing_method
    session.commit()
    methods.use(session, proposal, body(ai={"times": 3, "kinds": ["Design", "Build"], "check_hours": 2}, show=True))
    draft = draft_of(session, proposal)
    rows = {m.milestone: m for m in draft.pricing_model.milestones}
    assert list(rows) == ["Design", "Build", "Testing"] and rows["Build"].hours == 22  # 60 / 3 and the 2 hours of checking
    assert draft.pricing_model.total_hours == pytest.approx(sum(m.hours for m in rows.values()), abs=0.1) == pytest.approx(68.7, abs=0.1)
    assert draft.pricing_model.total_budget == price == pytest.approx(sum(m.estimate for m in rows.values()), abs=1)
    assert "Checking" not in draft.pricing and "| Milestone | Hours | Estimate | Notes |" in draft.pricing


def test_one_length_for_one_job_and_one_week_is_a_week(hourly):  # noqa: F811
    session, proposal = hourly
    methods.use(session, proposal, body(points=(1, 1, 1), ai={"times": 2, "kinds": ["Design"]}, show=True, hours_per_week="40"))
    text = draft_of(session, proposal).pricing
    assert "| Estimated timeline | 1 week |" in text and "| Time | 1 week | 1 week |" in text


def test_the_pricing_summary_is_in_plain_words_for_every_workspace_but_the_first(hourly):  # noqa: F811
    from dataclasses import replace

    from app.services.engagement import _rate_and_pace, from_pricing_model, with_plan_pace
    from app.services.identity import current_identity, export_name, identity_scope

    session, proposal = hourly
    draft = draft_of(session, proposal)
    old = ("| Blended billing rate | $150/hr |", "| Recommended weekly burn | ")
    assert all(label in draft.pricing for label in old) and all(label in with_plan_pace(draft.pricing, draft.pricing_model) for label in old)
    other = replace(current_identity(), settings=current_identity().settings.model_copy(update={"legal_name": "Pinewater IT"}))
    assert export_name(other) != "Hoyack"
    with identity_scope(other):  # a draft from before reads plain too
        text = with_plan_pace(draft.pricing, draft.pricing_model)
        glance = _rate_and_pace(from_pricing_model(draft.pricing_model, None))
    assert glance.startswith("Hourly rate: $150/hr. Work each week: ") and glance.endswith(" hrs/week.")
    assert "| Hourly rate | $150/hr |" in text and "| Work each week | " in text and not any(label in text for label in old)
