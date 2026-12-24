"""What a buyer reads about the effort behind an automatic price (17-14 step 1, item 1): one text for each case, in the
Pricing section, the cone's caption and its alternative text. It claims no calibration and prints no percentile jargon."""

import re
from types import SimpleNamespace

import pytest
from sqlmodel import Session

from app.models import Proposal
from app.services import engine_pricing_render as render
from app.services.charts import data as chart_data
from app.services.engine_pricing import _ai_work, _view, engine_offer_view
from tests.settings_fixtures import ACME
from tests.test_charts_data import build
from tests.test_engine_firm_rate import chain, engine, firm, plan_replies, scripted, sign_in_on  # noqa: F401
from tests.test_engine_pricing_render import approved_view
from tests.test_mixed_risk import risk_model
from tests.test_phase3_downstream import phase3_offer

JARGON = re.compile(r"\bP[5-8]0\b|calibrat|coverage|percentile|modeled", re.IGNORECASE)
HOURS = {"P50": "120.0", "P70": "141.7", "P80": "156.6"}


def offer(percentile=70, hours=HOURS, simulated=False, ai_work=None):
    return SimpleNamespace(hours=hours, priced_percentile=percentile, simulated=simulated, ai_work=ai_work)


@pytest.mark.parametrize("view, text", [
    (offer(50), "We expect about 120.0 hours of work."),
    (offer(70), "We expect about 120.0 hours of work. The price covers 141.7 hours."),
    (offer(80), "We expect about 120.0 hours of work. The price covers 156.6 hours."),
    (offer(70, {"P50": "127.4", "P70": "139.7", "P80": "150.0"}, simulated=True),
     "In our trials, half came in at or below 127.4 hours. The price covers 139.7 hours."),
    (offer(70, ai_work=["design", "build"]),
     "We expect about 120.0 hours of work. The price covers 141.7 hours. This counts on working with AI for design and build."),
])
def test_one_text_for_each_case(view, text):
    assert render.effort_range(view) == text


@pytest.mark.parametrize("percentile", [None, 50, 70, 80])
def test_the_cone_says_the_same_as_pricing_and_neither_prints_jargon(percentile):
    if percentile is None:  # today's unstated 70
        view, run = build()
    else:
        view, run = phase3_offer(percentile)
    text = render.effort_range(view)
    cone, heatmap = chart_data.cone_spec(view, run), chart_data.heatmap_spec(view, run)
    assert cone["caption"] == cone["alt"] == text
    buyer = [render.standard_pricing(view, {}, "Terms."), render.gov_content(view, "Terms."),
             *(spec[key] for spec in (cone, heatmap) for key in ("title", "caption", "alt"))]
    assert text in buyer[0] and text in buyer[1]
    assert not [found for value in buyer if (found := JARGON.search(value))]


@pytest.mark.parametrize("settled, start", [(True, "In our trials, half came in at or below "), (False, "We expect about ")])
def test_only_a_settled_simulation_is_told_as_trials(settled, start):
    _, run = phase3_offer(80, risk=risk_model())
    outputs = {**run.outputs, "risk": {**run.outputs["risk"], "converged": settled}}
    view = _view(SimpleNamespace(id=run.id, inputs=run.inputs, outputs=outputs), outputs["client"]["menu"][0], outputs["client"])
    assert render.effort_range(view).startswith(start)
    assert not JARGON.search(render.standard_pricing(view, {}, "Terms."))


@pytest.mark.parametrize("keys, words", [
    (["functional.build", "functional.design", "functional.build"], ["design", "build"]),
    (["test_qa.regression_suite"], ["regression suite"]),
    ([], None),
])
def test_the_ai_sentence_names_the_work_the_run_counted_on(keys, words):
    adjustments = [{"target": {"package_id": "WP-001", "coverage_key": key, "r_id": None}} for key in keys]
    assert _ai_work({"ai": {"adjustments": adjustments}}) == words
    assert _ai_work({"ai": None}) is None and _ai_work({}) is None


def rows(view, *ends):
    """The view with its alternatives and its own row ending on `ends`."""
    row = {**view.row, "end_date": ends[0]}
    return view.model_copy(update={"row": row, "alternatives": [
        {**view.alternatives[0], "resources": view.row["resources"] + n, "end_date": end} for n, end in enumerate(ends[1:], 1)]})


@pytest.mark.parametrize("rate, sooner, same_dates", [
    ("150", "Other team sizes. A larger team finishes sooner at the same price.", "Other team sizes."),
    (None, "Other team sizes. A larger team finishes sooner at a higher price because of the coordination it needs.",
     "Other team sizes. A larger team costs more because of the coordination it needs."),
])
def test_a_larger_team_finishes_sooner_only_when_it_does(rate, sooner, same_dates):
    view = approved_view(rate=rate)
    assert render.alternatives(rows(view, "2027-02-01", "2027-01-25", "2027-01-25")).startswith(sooner + "\n")
    assert render.alternatives(rows(view, "2027-01-25", "2027-01-25", "2027-01-25")).startswith(same_dates + "\n")


def test_a_firms_milestone_without_a_text_lists_its_tasks_without_points_or_hours(engine, firm):  # noqa: F811
    proposal = firm(client=100)
    chain(engine, proposal)
    with Session(engine) as session:
        view = engine_offer_view(session, session.get(Proposal, proposal.id))
    titles = [task["title"] for block in view.delivery_blocks for task in block["tasks"]]
    table = render.milestone_table(view, {})
    assert titles and all(title in table for title in titles)
    assert "story point" not in table and " hours)" not in table and "Verification" not in table
    assert "The agreed work." in render.milestone_table(view, {m["id"]: "The agreed work." for m in view.milestones})


def test_the_internal_workspace_keeps_its_milestone_text(engine, firm):  # noqa: F811
    proposal = firm(client=100, org=ACME)
    chain(engine, proposal)
    with Session(engine) as session:
        view = engine_offer_view(session, session.get(Proposal, proposal.id))
    table = render.milestone_table(view, {})
    assert "story points, 40.0 hours). Acceptance:" in table


@pytest.mark.parametrize("sizes, ends, sooner", [
    ((1, 2), ("2027-02-01", "2027-02-08", "2027-01-25"), False),  # one person more would finish later
    ((1, 2), ("2027-02-01", "2027-02-01", "2027-01-25"), False),  # one person more would change nothing
    ((-1, 1), ("2027-02-01", "2027-02-08", "2027-01-25"), True),
    ((-1, 1), ("2027-02-01", "2027-02-01", "2027-01-25"), False),
    ((0, 1), ("2027-02-01", "2027-02-08", "2027-01-25"), True),  # the same team at another pace says nothing about its size
])
def test_every_other_team_size_must_agree_that_a_larger_team_is_faster(sizes, ends, sooner):
    view = rows(approved_view(), *ends)
    size = view.row["resources"]
    view = view.model_copy(update={"alternatives": [{**row, "resources": size + n} for row, n in zip(view.alternatives, sizes)]})
    assert ("finishes sooner" in render.alternatives(view)) is sooner
