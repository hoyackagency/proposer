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
    assert "3 milestones, about 240 hours over 12 weeks at roughly 20 hours a week, for $36,000." in page(s, d)


def test_scope_cell_is_first_sentence():
    s, d = build()
    body = page(s, d)
    assert "| M1 | Delivers the thing. | 80 | $12,000.00 |" in body and "It also does more" not in body


def test_engine_summary_adds_completion_and_target():
    view = offer_view()
    s = from_offer_view(view, PaymentTerms(type="net", advance_percent=20))
    from app.services.engine_pricing_render import day
    end = s.phases[-1].end_date
    body = page(s, SimpleNamespace(pricing_model=None, scope_limitations=[]))
    assert f"Estimated completion {day(end.isoformat())}" in body.splitlines()[0]
    assert "target date" not in body.splitlines()[0] or s.target_date
    with_target = eg.EngagementSchedule(**{**s.__dict__, "target_date": date(end.year + 1, 1, 1)})
    assert f"the target date {day(with_target.target_date.isoformat())} is met." in page(with_target, SimpleNamespace(pricing_model=None, scope_limitations=[]))
    late = eg.EngagementSchedule(**{**s.__dict__, "target_date": date(end.year - 1, 1, 1)})
    assert "is not met at this team size." in page(late, SimpleNamespace(pricing_model=None, scope_limitations=[]))
    assert re.search(r"\| [A-Z][a-z]+ \d+, \d{4} \|", body)  # engine "When" cells are dates


@pytest.mark.parametrize("kind", ["deposit_monthly", "net", "substantial_completion", "upwork_escrow"])
def test_payment_rows_match_schedule(kind):
    s, d = build(kind=kind)
    body = page(s, d)
    for inv in s.invoices:
        assert f"| {money(inv.amount)} | {money(inv.cumulative)} |" in body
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


# Each draft below overflows at trim level `over` and fits at level `fits`. Step 1 (80-char cells) is invisible to the
# estimator, which does not count table text, so it is applied on the way to step 2's fit (two milestones keep the base page small).
SMALL = dict(n=2, kind="substantial_completion")
OVERFLOW = {
    1: (dict(SMALL, scope="w" * 300, rationale=SENTENCES, deferred=("a",), limits=("x" * 40,)), 0, 2),
    2: (dict(SMALL, rationale=SENTENCES, deferred=("a",), limits=("x" * 40,)), 1, 2),
    3: (dict(SMALL, limits=("x" * 100,) * 6), 3, 4),
    4: (dict(n=2, weeks=30, burn=1000, limits=("x" * 100,) * 3), 5, 6),
}


@pytest.mark.parametrize("step", [1, 2, 3, 4])
def test_trim_step(step):
    kw, over, fits = OVERFLOW[step]
    s, d = build(**kw)
    body = page(s, d)
    assert glance_units(at_level(s, d, over)) > PAGE_UNIT_CAPACITY
    assert body == at_level(s, d, fits) and glance_units(body) <= PAGE_UNIT_CAPACITY
    if step == 1:
        assert "w" * 79 + "…" in body and "w" * 80 not in body
    if step == 2:
        assert 0 < body.count("- Assumption") <= 3 and "Deferred" not in body
    if step == 3:
        assert "**Assumptions**" not in body and body.count("- x") == 3 and eg.OUT_OF_SCOPE_POINTER in body
    if step == 4:
        assert re.search(r"\| … \| \d+ more monthly invoices", body)
        assert "| Month 5 | Month 5 |" in body and "| Deposit |" in body and "| Month 2 |" in body and "| Month 3 |" not in body


def test_pointer_alone_when_three_bullets_do_not_fit():
    s, d = build(**SMALL, limits=("x" * 160,) * 6, rationale=SENTENCES)
    body = page(s, d)
    assert "**Out of scope**" in body and "- x" not in body and eg.OUT_OF_SCOPE_POINTER in body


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
