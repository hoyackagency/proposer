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
          burn=3000, kind="deposit_monthly", notes=()):
    ms = [PricingMilestoneEstimate(milestone=f"M{i}", scope=scope, hours=80, estimate=12000) for i in range(1, n + 1)]
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=20, weekly_burn=burn, timeline_weeks=weeks,
                             total_hours=80 * n, total_budget=12000 * n, milestones=ms, constraint_rationale=rationale,
                             deferred_items=list(deferred))
    schedule = from_pricing_model(model, PaymentTerms(type=kind, advance_percent=20))
    draft = SimpleNamespace(pricing_model=model, scope_limitations=list(limits), adversarial_estimate_notes=list(notes))
    return schedule, draft


def page(schedule, draft, **over):
    kw = dict(terms_text=TERMS_TEXT, support_text=None, scope_hidden=False, chart=True)
    return glance_markdown(schedule, draft, **{**kw, **over})


def at_level(schedule, draft, level):
    return eg._compose(schedule, draft, eg._TRIM_LEVELS[level], terms_text=TERMS_TEXT, support_text=None, scope_hidden=False, chart=True)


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
    assert first == (f"{len(s.phases)} milestones, about {hours(s.total_hours)} hours over {round(s.timeline_weeks)} weeks "
                     f"at roughly {hours(s.weekly_hours)} hours a week, for {money(s.total_price)}. "
                     f"Estimated completion {day(s.phases[-1].end_date.isoformat())}.")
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
    assert "| Deposit | $7,200 | $7,200 |" in body and "| Month 1 | Month 1 | $13,035 |" in body
    s, d = build(weeks=24, burn=1001)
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
    assert "| Kickoff | Deposit |" in body and "| Month 1 | Month 1 |" in body and "| Week 24 | Final |" in body


def test_no_terms_no_payment_table():
    s, d = build()
    body = page(s, d, terms_text=None)
    assert "| When |" not in body and "<!-- chart:investment -->" not in body and "Payment terms" not in body


def test_chart_off_keeps_table():
    s, d = build()
    body = page(s, d, chart=False)
    assert "| When |" in body and "chart:investment" not in body


def test_support_sentence_follows_terms():
    s, d = build()
    body = page(s, d, support_text="Support is 15% a year.")
    assert f"{TERMS_TEXT} Support is 15% a year." in body


def test_glance_hides_out_of_scope_when_scope_hidden():
    s, d = build(limits=("Secret exclusion text.",))
    body = page(s, d, scope_hidden=True)
    assert "Out of scope" not in body and "Secret exclusion" not in body


def test_empty_assumptions_omitted():
    s, d = build(rationale="", deferred=())
    assert "**Assumptions**" not in page(s, d)


def test_deferred_items_listed():
    s, d = build(**SMALL, rationale="One.", deferred=("Reporting", "Mobile"))
    assert "- Deferred to a later phase: Reporting; Mobile." in page(s, d)


def test_assumptions_capped_at_five_sentences():
    s, d = build(n=1, rationale=" ".join(f"S{i} here." for i in range(9)), deferred=())
    assert page(s, d).count("- S") == 5


def test_out_of_scope_truncated_with_pointer():
    s, d = build(limits=("y" * 300,) + tuple(f"L{i}." for i in range(8)))
    body = page(s, d)
    assert eg.OUT_OF_SCOPE_POINTER in body and "y" * 161 not in body and body.count("- L") + body.count("- y") <= 6


# Each draft overflows at ladder level `over` and fits exactly at level `fits`
# (levels: 0 untrimmed, 1 cells, 2 collapse, 3 assumptions 3, 4 exclusions 3, 5 assumptions 1, 6 exclusions 1).
SMALL = dict(n=2, kind="substantial_completion")
LONG = ("x" * 100,) * 6
OVERFLOW = {
    1: (dict(SMALL, scope="w" * 300, rationale=SENTENCES, deferred=("a",), limits=("x" * 40,)), 0, 3),
    2: (dict(n=2, weeks=30, burn=1000, rationale="One.", limits=("x" * 40,)), 1, 2),
    3: (dict(SMALL, rationale=SENTENCES, deferred=("a",), limits=("x" * 40,)), 2, 3),
    4: (dict(SMALL, limits=LONG), 3, 4),
    5: (dict(SMALL, rationale=SENTENCES, deferred=("a",), limits=("x" * 60,) * 3), 4, 5),
    6: (dict(SMALL, rationale=SENTENCES, deferred=("a",), limits=("x" * 100,) * 6), 5, 6),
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
        assert "| Month 1 |" in body and "| Month 2 |" not in body and "| Month 5 | Month 5 |" in body
    if step == 3:
        assert body.count("- Assumption") == 3 and "Deferred" not in body
    if step == 4:
        assert body.count("- x") == 3 and eg.OUT_OF_SCOPE_POINTER in body
    if step == 5:
        assert body.count("- Assumption") == 1
    if step == 6:
        assert body.count("- x") == 1 and body.count("- Assumption") == 1 and eg.OUT_OF_SCOPE_POINTER in body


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
    assert "**Assumptions**" in body and body.count("- Assumption") >= 1 and "**Out of scope**" in body and body.count("- Limitation") >= 1
    assert "<!-- chart:investment -->" in body


def test_lists_never_trimmed_to_zero_even_when_overflowing():
    s, d = build(n=12, rationale=SENTENCES, limits=LONG, weeks=40, burn=400)
    body = page(s, d)
    assert glance_units(body) > PAGE_UNIT_CAPACITY and "- Assumption" in body and "- x" in body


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
