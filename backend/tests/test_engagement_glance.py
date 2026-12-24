import re
from datetime import date
from types import SimpleNamespace

import pytest

from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate
from app.services import engagement as eg
from app.services.document_service import PAGE_UNIT_CAPACITY
from app.services.engagement import GLANCE_HEADING, from_offer_view, from_pricing_model, glance_markdown, glance_units
from app.services.engine_pricing_render import money
from app.services.export_check.checks import INTERNAL_RES
from tests.engine_run_fixtures import offer_view

TERMS_TEXT = "Payment terms: Hoyack will invoice monthly based on time accrued."
SENTENCES = " ".join(f"Assumption {i} is stated here in a fairly long sentence to take up room." for i in range(1, 6))


def build(n=3, scope="Delivers the thing. It also does more.", rationale="", deferred=(), limits=("Not included.",), weeks=12,
          burn=3000, kind="deposit_monthly", notes=(), rate=150, weekly=20):
    ms = [PricingMilestoneEstimate(milestone=f"M{i}", scope=scope, hours=80, estimate=12000) for i in range(1, n + 1)]
    model = PricingCostModel(billing_rate=rate, recommended_weekly_hours=weekly, weekly_burn=burn, timeline_weeks=weeks,
                             total_hours=80 * n, total_budget=12000 * n, milestones=ms, constraint_rationale=rationale,
                             deferred_items=list(deferred))
    schedule = from_pricing_model(model, PaymentTerms(type=kind, advance_percent=20))
    draft = SimpleNamespace(pricing_model=model, scope_limitations=list(limits), adversarial_estimate_notes=list(notes))
    return schedule, draft


def page(schedule, draft, **over):
    kw = dict(terms_text=TERMS_TEXT, scope_hidden=False, chart=True)
    return glance_markdown(schedule, draft, **{**kw, **over})


def at_level(schedule, draft, level):
    return eg._compose(schedule, draft, eg._TRIM_LEVELS[level], terms_text=TERMS_TEXT, scope_hidden=False, chart=True)


def test_order():
    s, d = build(**SMALL, rationale="Only one assumption.")
    body = page(s, d)
    marks = ("milestones, about", "| Milestone | What it delivers |", "| When | Invoice |", "<!-- chart:investment -->",
             "**Assumptions**", "**Out of scope**")
    idx = [body.index(m) for m in marks]
    assert idx == sorted(idx)


def test_summary_sentence():
    s, d = build()
    assert page(s, d).splitlines()[0] == "3 milestones, about 240 hours over 12 weeks at roughly 20 hours a week, for $36,000."


def test_summary_drops_the_weekly_clause_without_a_weekly_figure():
    s, d = build(weekly=0)
    assert page(s, d).splitlines()[0] == "3 milestones, about 240 hours over 12 weeks, for $36,000."


def test_scope_cell_is_first_sentence():
    s, d = build()
    body = page(s, d)
    assert "| M1 | Delivers the thing. | 80 | $12,000 |" in body and "It also does more" not in body


NO_DRAFT = SimpleNamespace(pricing_model=None, scope_limitations=[])
NET = PaymentTerms(type="net", advance_percent=20)

VERDICTS = {
    "met": dict(meets_target=True, verdict=None),
    "not achievable at any team size": dict(meets_target=False, verdict="not_achievable"),
    "not met by any team size offered": dict(meets_target=False, verdict="not_met_offered"),
    "not met at this team size": dict(meets_target=False, verdict="not_met"),
}


def targeted_view(meets_target, verdict):
    view = offer_view()
    end = view.row["end_date"]
    row = {**view.row, "meets_target": meets_target, "done_by_target_pct": None if meets_target else 60}
    target = {"date": end, "verdict": verdict, "chain_end": end}
    return view.model_copy(update={"row": row, "target_date": end, "target": target})


def test_engine_summary_uses_engine_formats_and_completion():
    from app.services.engine_pricing_render import day, hours, money
    view = offer_view()
    s = from_offer_view(view, NET)
    first = page(s, NO_DRAFT).splitlines()[0]
    # Engine Pricing states the team's pace, never an hours-a-week average, so the summary prints none.
    assert first == (f"{len(s.phases)} milestones, about {hours(s.total_hours)} hours over {round(s.timeline_weeks)} weeks, "
                     f"for {money(s.total_price)}. Estimated completion {day(s.phases[-1].end_date.isoformat())}.")
    assert s.target_state is None and re.search(r"\| [A-Z][a-z]+ \d+, \d{4} \| ", page(s, NO_DRAFT))


@pytest.mark.parametrize("state", list(VERDICTS))
def test_engine_target_state_matches_pricing_key_dates(state):
    from app.services.engine_pricing_render import day, key_dates, target_state
    spec = VERDICTS[state]
    view = targeted_view(spec["meets_target"], spec["verdict"])
    assert target_state(view) == state
    s = from_offer_view(view, NET)
    assert s.target_state == state
    first = page(s, NO_DRAFT).splitlines()[0]
    assert first.endswith(f"; the target date {day(view.target_date)} is {state}.")
    assert f"| Target date | {day(view.target_date)} ({state}) |" in key_dates(view)


def test_model_basis_has_no_target_state():
    s, _ = build()
    assert s.target_state is None


def fmt(value):
    """Model-basis invoice money: whole dollars when whole, cents otherwise."""
    return f"${value:,.0f}" if round(value * 100) % 100 == 0 else money(value)


def test_model_invoice_cents_print_only_when_needed():
    s, d = build()
    body = page(s, d)
    assert "| Deposit | $7,200 | $7,200 |" in body and "| Month 1 | Monthly invoice | $10,428 |" in body
    s, d = build(weeks=13, burn=1001)
    assert any(round(i.amount * 100) % 100 for i in s.invoices) and re.search(r"\| \$\d[\d,]*\.\d{2} \|", page(s, d))


@pytest.mark.parametrize("kind", ["deposit_monthly", "net", "substantial_completion", "upwork_escrow"])
def test_payment_rows_match_schedule(kind):
    s, d = build(kind=kind)
    body = page(s, d)
    for inv in s.invoices:
        assert f"| {fmt(inv.amount)} | {fmt(inv.cumulative)} |" in body
    assert body.count("<!-- chart:investment -->") == 1


def test_when_column_model_basis():
    s, d = build(weeks=24, burn=1000)
    body = page(s, d)
    assert "| Kickoff | Deposit |" in body and "| Month 1 | Monthly invoice |" in body and "| Week 24 | Final |" in body
    assert "| Month 1 | Month 1 |" not in body


@pytest.mark.parametrize("week, when", [(2.5, "Week 3"), (3.5, "Week 4"), (2.49, "Week 2"), (0.4, "Week 1")])
def test_when_rounds_weeks_half_up(week, when):
    s, _ = build()
    assert eg._when(s, eg.Invoice("M1 acceptance", week, None, 1.0, 1.0)) == when


def test_no_terms_no_payment_table():
    s, d = build()
    body = page(s, d, terms_text=None)
    assert "| When |" not in body and "<!-- chart:investment -->" not in body and "Payment terms" not in body


def test_chart_off_keeps_table():
    s, d = build()
    body = page(s, d, chart=False)
    assert "| When |" in body and "chart:investment" not in body


def test_glance_prints_the_payment_table_without_the_terms_or_support_sentence():
    s, d = build()
    for level in range(len(eg._TRIM_LEVELS)):
        body = at_level(s, d, level)
        assert "| When | Invoice | Amount | Cumulative |" in body
        assert "Payment terms:" not in body and "Ongoing support" not in body
    assert "| When |" not in page(build()[0], d, terms_text=None)  # terms_text still decides whether a table prints


def test_glance_hides_out_of_scope_when_scope_hidden():
    s, d = build(limits=("Secret exclusion text.",))
    body = page(s, d, scope_hidden=True)
    assert "Out of scope" not in body and "Secret exclusion" not in body


def test_empty_assumptions_omitted():
    s, d = build(rationale="Internal reasoning.", deferred=(), rate=0, weekly=0)
    assert "**Assumptions**" not in page(s, d)


def test_assumptions_state_the_rate_and_pace_as_pricing_prints_them():
    from app.services.commercial import hourly_terms_sentence
    from app.services.proposal_writer_service import _render_pricing_model_markdown
    from tests.settings_fixtures import HOYACK_SETTINGS
    s, d = build(**SMALL)
    body = page(s, d)
    assert "- Blended billing rate of $150/hr, at a recommended 13.33 hrs/week." in body
    pricing = _render_pricing_model_markdown(d.pricing_model, hourly_terms_sentence(HOYACK_SETTINGS.commercial))
    assert "| Blended billing rate | $150/hr |" in pricing and "| Recommended weekly burn | 13.33 hrs/week ($2,000/week) |" in pricing
    assert "- Blended billing rate of $150/hr." in page(*build(**SMALL, weekly=0))
    assert "- Recommended pace of 13.33 hrs/week." in page(*build(**SMALL, rate=0))


def test_engine_assumption_is_the_team_line_pricing_prints():
    from app.services.engine_pricing_render import pricing_summary, team
    view = offer_view()
    s = from_offer_view(view, NET)
    line = team(view.row["resources"], view.row["pace"])
    assert f"- Team: {line}." in page(s, NO_DRAFT) and f"| Team | {line} |" in pricing_summary(view, "")


def test_rationale_never_printed():
    rationale = "These are provisional internal T&M planning allowances. Budget fit at $60,000 is not yet demonstrated."
    s, d = build(**SMALL, rationale=rationale, deferred=("Reporting",))
    for level in range(len(eg._TRIM_LEVELS)):
        body = at_level(s, d, level)
        assert "internal" not in body and "$60,000" not in body and "provisional" not in body


def test_deferred_items_listed():
    s, d = build(**SMALL, rationale="One.", deferred=("Reporting", "Mobile"))
    assert "- Deferred to a later phase: Reporting; Mobile." in page(s, d)


def test_deferred_items_trailing_punctuation_stripped():
    s, d = build(**SMALL, deferred=("Reporting rollout.", "Mobile app;", "Exports:"))
    body = page(s, d)
    assert "- Deferred to a later phase: Reporting rollout; Mobile app; Exports." in body
    assert ".;" not in body and ".." not in body


def test_out_of_scope_truncated_with_pointer():
    s, d = build(limits=("y" * 300,) + tuple(f"L{i}." for i in range(8)))
    body = page(s, d)
    assert eg.OUT_OF_SCOPE_POINTER in body and "y" * 161 not in body and body.count("- L") + body.count("- y") <= 6


# Each draft overflows at ladder level `over` and fits exactly at level `fits`
# (levels: 0 untrimmed, 1 cells, 2 collapse, 3 exclusions 3, 4 assumptions 1, 5 exclusions 1).
SMALL = dict(n=2, kind="substantial_completion")
LONG = ("x" * 100,) * 6
DEFERRED = "Deferred work item described at some length to take room on the page "
OVERFLOW = {
    1: (dict(SMALL, scope="w" * 300, limits=("x" * 60,) * 6), 0, 3),
    2: (dict(n=2, weeks=30, burn=1000, limits=("x" * 40,)), 1, 2),
    3: (dict(SMALL, limits=("x" * 60,) * 6), 2, 3),
    4: (dict(SMALL, deferred=(DEFERRED * 10,), limits=("x" * 60,) * 3), 3, 4),
    5: (dict(SMALL, deferred=(DEFERRED * 10,), limits=LONG), 4, 5),
}


@pytest.mark.parametrize("step", sorted(OVERFLOW))
def test_trim_step(step):
    kw, over, fits = OVERFLOW[step]
    s, d = build(**kw)
    body = page(s, d)
    assert glance_units(at_level(s, d, over)) > PAGE_UNIT_CAPACITY
    assert glance_units(at_level(s, d, fits)) <= PAGE_UNIT_CAPACITY
    assert body == at_level(s, d, fits)
    if step == 1:
        assert "w" * 79 + "…" in body and "w" * 80 not in body
    if step == 2:
        assert re.search(r"\| … \| \d+ more monthly invoices \| \$[\d,.]+ \| \$[\d,.]+ \|", body)
        assert "| Month 1 |" in body and "| Month 2 |" not in body and "| Week 30 | Final | $2,515.20 |" in body
    if step == 3:
        assert body.count("- x") == 3 and eg.OUT_OF_SCOPE_POINTER in body
    if step == 4:
        assert body.count("- Blended billing rate") == 1 and "Deferred to a later phase" not in body
    if step == 5:
        assert body.count("- x") == 1 and body.count("- Blended billing rate") == 1 and eg.OUT_OF_SCOPE_POINTER in body


def test_collapse_amount_is_the_hidden_rows_sum():
    s, d = build(**OVERFLOW[2][0])
    hidden = eg._hidden_months(s)
    total = sum(round(s.invoices[i].amount * 100) for i in hidden)
    body = page(s, d)
    assert f"| … | {len(hidden)} more monthly invoices | {fmt(total / 100)} |" in body


@pytest.mark.parametrize("n", [3, 4, 5])
def test_realistic_drafts_keep_an_assumption_and_an_exclusion(n):
    limits = tuple(f"Limitation number {i}: " + "x" * 110 + "." for i in range(6))
    s, d = build(n=n, scope="Delivers the milestone with some real description of the work. More.", rationale=SENTENCES,
                 deferred=("Reporting", "Mobile app"), limits=limits, weeks=20, burn=2000)
    body = page(s, d)
    assert "**Assumptions**" in body and body.count("- Blended billing rate") == 1 and "**Out of scope**" in body and body.count("- Limitation") >= 1
    assert "<!-- chart:investment -->" in body


def test_lists_never_trimmed_to_zero_even_when_overflowing():
    s, d = build(n=12, rationale=SENTENCES, limits=LONG, weeks=40, burn=400)
    body = page(s, d)
    assert glance_units(body) > PAGE_UNIT_CAPACITY and "- Blended billing rate" in body and "- x" in body


def test_chart_never_trimmed():
    s, d = build(n=12, rationale=SENTENCES, limits=("x" * 150,) * 6, weeks=40, burn=400)
    assert "<!-- chart:investment -->" in page(s, d)


def test_overflow_allowed_after_all_steps():
    s, d = build(n=40, weeks=40)
    body = page(s, d)
    assert glance_units(body) > PAGE_UNIT_CAPACITY and body.startswith("40 milestones")


def test_no_internal_words():
    s, d = build(rationale=SENTENCES, deferred=("a",), limits=("x" * 150,) * 6)
    for body in (page(s, d), page(s, d, scope_hidden=True), page(s, d, chart=False)):
        assert not any(rx.search(body) for rx in INTERNAL_RES)


def test_never_reads_adversarial_notes():
    s, d = build(notes=["SECRET-NOTE"])
    assert "SECRET-NOTE" not in page(s, d)


def test_heading_constant():
    assert GLANCE_HEADING == "Engagement at a Glance"


def test_clip_ends_at_a_word() -> None:
    """§3.3 item 4: a glance cell ends at a whole word plus '…' ('Old Mill par…' was 25's p. 3); one long word is still cut hard."""
    assert eg._clip("Old Mill parking lot configuration and staff entrance", 30) == "Old Mill parking lot…"
    assert eg._clip("w" * 100, 80) == "w" * 79 + "…" and eg._clip("short   text", 30) == "short text"
