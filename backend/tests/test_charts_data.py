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
