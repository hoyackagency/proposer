import json
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.models.engine_run import EngineRun
from app.services.charts import data
from app.services.engine_pricing import _view
from app.services.engine_runs.pipeline import run_engines
from tests.engine_run_fixtures import synthetic_input

UNSAFE = ("utiliz", "margin", "floor", "gross", "engine unit", "isbsg", "cost rate", "pdr", "loaded")


def build(row_id="R2@30", **capacity):
    inputs = synthetic_input(resources_max=capacity.pop("resources_max", 4), **capacity)
    result = run_engines(inputs)
    run = EngineRun(proposal_id=uuid4(), status=result.status, inputs_json=inputs.model_dump_json(),
                    outputs_json=json.dumps(result.outputs), versions_json="{}", adopted=True)
    client = result.outputs["client"]
    view = _view(run, next(r for r in client["menu"] if r["row_id"] == row_id), client)
    return view, run


def test_cone_matches_the_run_and_rises() -> None:
    view, run = build()
    spec = data.cone_spec(view, run)
    hours = [Decimal(p["hours"]) for p in spec["points"]]
    assert [p["p"] for p in spec["points"]] == [10, 20, 30, 50, 70, 80, 90]
    assert hours == sorted(hours) and len(set(hours)) == 7
    by_p = {p["p"]: Decimal(p["hours"]) for p in spec["points"]}
    for p in (50, 70, 80):
        assert by_p[p] == Decimal(view.hours[f"P{p}"])
    assert next(p for p in spec["points"] if p["p"] == 70)["date"] == view.row["end_date"]
    dates = [p["date"] for p in spec["points"]]
    assert dates == sorted(dates)
    assert {p["p"] for p in spec["points"] if p["marked"]} == {50, 70, 80}


def test_heatmap_rows_rise_and_offer_hits_seventy_percent() -> None:
    view, run = build()
    spec = data.heatmap_spec(view, run)
    assert 2 <= len(spec["rows"]) <= 8 and sum(r["offer"] for r in spec["rows"]) == 1
    for row in spec["rows"]:
        assert row["cells"] == sorted(row["cells"]) and all(0 <= c <= 1 for c in row["cells"])
    offer = next(r for r in spec["rows"] if r["offer"])
    end = date.fromisoformat(view.row["end_date"])
    index = next(i for i, m in enumerate(spec["months"]) if date.fromisoformat(m["end"]) >= end)
    assert offer["cells"][index] >= 0.70


def test_heatmap_needs_two_rows() -> None:
    view, run = build(row_id="R1@30", resources_max=1)
    with pytest.raises(data.ChartOmitted):
        data.heatmap_spec(view, run)
    data.cone_spec(view, run)
    data.timeline_spec(view)


def test_target_outside_columns_is_not_marked() -> None:
    view, run = build()
    early = view.model_copy(update={"target_date": "2020-01-31"})
    assert data.heatmap_spec(early, run)["target_index"] is None
    assert data.timeline_spec(early)["target"] is None


def test_columns_capped_at_24() -> None:
    view, run = build()
    stretched = view.model_copy(update={"row": {**view.row, "end_date": "2031-12-31"}})
    assert len(data.heatmap_spec(stretched, run)["months"]) <= 24


def test_timeline_bars_chain_from_start() -> None:
    view, run = build()
    spec = data.timeline_spec(view)
    assert spec["bars"][0]["begin"] == view.start_date
    for prev, nxt in zip(spec["bars"], spec["bars"][1:]):
        assert nxt["begin"] == prev["end"]
    assert spec["bars"][-1]["end"] == view.row["end_date"] == spec["final"]
    assert all(len(b["label"]) <= 48 for b in spec["bars"])


def test_specs_are_client_safe() -> None:
    view, run = build()
    text = json.dumps([data.cone_spec(view, run), data.heatmap_spec(view, run), data.timeline_spec(view)]).lower()
    assert not [w for w in UNSAFE if w in text]
    for spec in (data.cone_spec(view, run), data.heatmap_spec(view, run), data.timeline_spec(view)):
        assert spec["source"] == "Hoyack estimate" and spec["title"] and spec["caption"] and spec["alt"]
        assert spec["width"] == 624


def test_no_milestones_or_hours_omit() -> None:
    view, run = build()
    with pytest.raises(data.ChartOmitted):
        data.timeline_spec(view.model_copy(update={"milestones": [], "milestone_dates": []}))
    with pytest.raises(data.ChartOmitted):
        data.cone_spec(view.model_copy(update={"hours": {"P50": "0", "P70": "0", "P80": "0"}}), run)


def test_heatmap_runs_one_month_past_the_latest_end() -> None:
    view, run = build()
    spec = data.heatmap_spec(view, run)
    latest = max(date.fromisoformat(r["end_date"]) for r in run.outputs["client"]["menu"]
                 if r.get("priced") and r.get("selectable") and r["pace"] == view.row["pace"])
    ends = [date.fromisoformat(m["end"]) for m in spec["months"]]
    assert ends == sorted(set(ends))
    following = (latest.year + (latest.month == 12), latest.month % 12 + 1)
    assert len(ends) == 24 or (ends[-1].year, ends[-1].month) == following


def test_months_helper_mid_month_and_month_end() -> None:
    assert data._months(date(2026, 11, 17), date(2027, 2, 10)) == [
        date(2026, 11, 30), date(2026, 12, 31), date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)]
    assert data._months(date(2026, 11, 17), date(2027, 1, 31)) == [
        date(2026, 11, 30), date(2026, 12, 31), date(2027, 1, 31), date(2027, 2, 28)]
    assert len(data._months(date(2026, 1, 1), date(2040, 1, 1))) == 24


@pytest.mark.parametrize("start", [date(2026, 11, 17), date(2026, 11, 14)])
def test_offer_hits_seventy_percent_at_its_end_month_for_odd_starts(start) -> None:
    holidays = [date(2026, 11, 26), date(2026, 12, 25), date(2027, 1, 1)]
    view, run = build(start_date=start, holidays=holidays)
    spec = data.heatmap_spec(view, run)
    offer = next(r for r in spec["rows"] if r["offer"])
    end = date.fromisoformat(view.row["end_date"])
    index = next(i for i, m in enumerate(spec["months"]) if date.fromisoformat(m["end"]) >= end)
    assert offer["cells"][index] >= 0.70
    assert f"{round(offer['cells'][index] * 100)}%" in spec["alt"]


def test_repeated_milestone_dates_chain_zero_length_bars() -> None:
    view, run = build()
    first = view.milestone_dates[0]["end_date"]
    dates = [{**d, "end_date": first} for d in view.milestone_dates]
    spec = data.timeline_spec(view.model_copy(update={"milestone_dates": dates}))
    for prev, nxt in zip(spec["bars"], spec["bars"][1:]):
        assert nxt["begin"] == prev["end"]


def test_missing_milestone_date_omits() -> None:
    view, run = build()
    with pytest.raises(data.ChartOmitted):
        data.timeline_spec(view.model_copy(update={"milestone_dates": view.milestone_dates[:-1]}))


# --- WS12 schedule charts ---------------------------------------------------------------------------------------

from app.schemas.payment_terms import PaymentTerms  # noqa: E402
from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate  # noqa: E402
from app.services import charts  # noqa: E402
from app.services.engagement import from_pricing_model  # noqa: E402
from app.services.engine_pricing_render import MARKER_RE  # noqa: E402


def _schedule(kind="deposit_monthly", milestones=3, advance=20, weeks=12):
    ms = [PricingMilestoneEstimate(milestone=f"M{i + 1}", scope="s", hours=80, estimate=12000) for i in range(milestones)]
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=weeks,
                             total_hours=80 * milestones, total_budget=12000 * milestones, milestones=ms)
    return from_pricing_model(model, PaymentTerms(type=kind, advance_percent=advance))


def test_phases_spec_bars() -> None:
    spec = data.phases_spec(_schedule())
    assert spec["kind"] == "phases" and len(spec["bars"]) == 3 and spec["height"] == 70 + 30 * 3 and spec["axis"] == "weeks"
    assert spec["bars"][0]["begin"] == 0 and spec["bars"][-1]["end"] == 12 and spec["width"] == 624


def test_hours_spec_bars() -> None:
    spec = data.hours_spec(_schedule())
    assert [b["hours"] for b in spec["bars"]] == [80, 80, 80] and spec["height"] == 60 + 26 * 3


def test_investment_spec_points() -> None:
    spec = data.investment_spec(_schedule())
    assert spec["points"][-1]["cumulative"] == 36000 and spec["total"] == 36000 and spec["height"] == 300
    assert spec["axis"] == "weeks"


def test_glance_investment_spec_uses_glance_height(monkeypatch) -> None:
    """The glance chart is drawn at the glance height instead of being scaled by CSS (A4): the spec takes a height
    (default 300), the resolver asks for the glance height for `investment` (it prints only on the glance page,
    engagement_binding.py:14,71), and the CSS cap that shrank its labels to 4.6 pt is gone."""
    from app.services import design_tokens as dt
    from app.services.charts import render

    assert dt.GLANCE_CHART_HEIGHT_PX == 182  # 1.9 in at 96 dpi: the footprint the glance one-page tests were calibrated on
    assert "max-height: 1.9in" not in dt.TOKEN_CHART_CSS
    s = _schedule()
    plain, glance = data.investment_spec(s), data.investment_spec(s, height=dt.GLANCE_CHART_HEIGHT_PX)
    assert plain["height"] == 300 and glance["height"] == 182
    assert {k: v for k, v in glance.items() if k != "height"} == {k: v for k, v in plain.items() if k != "height"}
    seen: list[dict] = []

    def spy(spec, cache_dir=None):
        seen.append(spec)
        raise data.ChartOmitted("spy")

    monkeypatch.setattr(render, "render_chart", spy)
    charts.resolve(schedule=s, kinds=("investment", "phases"))
    assert [(spec["kind"], spec["height"]) for spec in seen] == [("investment", 182), ("phases", 70 + 30 * 3)]


def test_investment_needs_two_invoices() -> None:
    with pytest.raises(data.ChartOmitted):
        data.investment_spec(_schedule("substantial_completion", advance=0))


def test_trivial_schedule_omits_phases_and_hours() -> None:
    one = _schedule(milestones=1)
    for make in (data.phases_spec, data.hours_spec):
        with pytest.raises(data.ChartOmitted):
            make(one)


def test_schedule_specs_client_safe() -> None:
    s = _schedule()
    blob = json.dumps([data.phases_spec(s), data.hours_spec(s), data.investment_spec(s)]).lower()
    assert not [w for w in UNSAFE if w in blob]


def test_alt_sentences() -> None:
    s = _schedule()
    assert "3 milestones over 12 weeks" in data.phases_spec(s)["alt"]
    assert "$36,000" in data.investment_spec(s)["alt"]


def test_kinds_and_max_charts() -> None:
    s = _schedule()
    assert data.KINDS == ("heatmap", "timeline", "cone", "phases", "hours", "investment")
    assert charts.MAX_CHARTS == 4
    assert charts.kinds_for("model", s) == ("phases", "hours", "investment")
    assert len(charts.kinds_for("engine", s)) == charts.MAX_CHARTS == 4


def test_trivial_schedule_kinds() -> None:
    assert charts.kinds_for("model", _schedule(milestones=1)) == ("investment",)


def test_marker_re_generic() -> None:
    assert MARKER_RE.match("<!-- chart:investment -->") and MARKER_RE.match("<!-- chart:phases -->")
    assert not MARKER_RE.match("<!-- chart:Bad1 -->")


def test_schedule_chart_hour_labels_match_pricing() -> None:
    import dataclasses

    from tests.engine_run_fixtures import offer_view
    from app.services.engagement import from_offer_view
    from app.services.engine_pricing_render import hours as fmt_hours

    ms = [PricingMilestoneEstimate(milestone=f"M{i + 1}", scope="s", hours=h, estimate=1000) for i, h in enumerate((12.5, 30))]
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=10, weekly_burn=1500, timeline_weeks=5,
                             total_hours=42.5, total_budget=2000, milestones=ms)
    s = from_pricing_model(model, None)
    for make in (data.phases_spec, data.hours_spec):
        assert [b["hours_label"] for b in make(s)["bars"]] == ["12.5", "30"]  # Pricing's {hours:g}, never "13"
    engine = from_offer_view(offer_view(), None)
    assert [b["hours_label"] for b in data.hours_spec(engine)["bars"]] == [fmt_hours(p.hours) for p in engine.phases]
    # The alt total is the schedule's total, which Pricing prints, not a re-sum of the bars.
    assert "totalling 50 hours" in data.hours_spec(dataclasses.replace(s, total_hours=50.0))["alt"]


def test_chart_scripts_print_the_hours_label() -> None:
    from pathlib import Path

    static = Path(data.__file__).resolve().parents[2] / "charts_static"
    for name in ("hours.js", "phases.js"):
        script = (static / name).read_text()
        assert 'b.hours_label + " h"' in script and 'num(b.hours) + " h"' not in script
