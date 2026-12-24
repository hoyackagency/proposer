import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.models.engine_run import EngineRun
from app.services.charts import data
from app.services.identity import ExportIdentity, identity_scope
from app.services.org_settings_seed import neutral_identity
from tests.identity_fixtures import other_identity
from tests.settings_fixtures import ACME, CLIENT_ORG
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


def test_the_source_caption_follows_the_workspace() -> None:
    """Criterion 8: a client workspace's charts are captioned with its own name, or "Estimate" when it has none; the
    seed keeps its caption."""
    view, run = build()
    specs = lambda: (data.cone_spec(view, run), data.heatmap_spec(view, run), data.timeline_spec(view))  # noqa: E731
    assert {spec["source"] for spec in specs()} == {data.SOURCE}
    with identity_scope(ExportIdentity(other_identity(), ACME)):
        assert {spec["source"] for spec in specs()} == {f"{other_identity().legal_name} estimate"}
    with identity_scope(ExportIdentity(neutral_identity(), CLIENT_ORG)):
        assert {spec["source"] for spec in specs()} == {"Estimate"}
        assert not [spec for spec in specs() if "Hoyack" in json.dumps(spec)]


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


def test_part_of_a_week_is_a_week_in_the_chart_texts_as_in_pricing() -> None:
    from dataclasses import replace

    s = replace(_schedule(weeks=3), timeline_weeks=2.5)
    assert "3 milestones over 3 weeks" in data.phases_spec(s)["alt"]
    spec = data.milestone_spec(s)
    assert spec["title"].endswith("in 3 weeks") and spec["alt"].endswith("over 3 weeks.") and spec["weeks"] == 2.5


def test_kinds_and_max_charts() -> None:
    s = _schedule()
    assert data.KINDS == ("heatmap", "timeline", "cone", "phases", "hours", "investment")  # the two marker paths, unchanged
    assert data.KIT_KINDS == ("pricing_bar", "kpi_before_after", "risk_heatmap", "phase_gate", "milestone")  # drawn only through resolve_kit, never by a marker
    assert charts.MAX_CHARTS == 5  # Task 7: the pass budgets five charts or tables, counting today's glance and Pricing charts
    assert charts.kinds_for("model", s) == ("phases", "investment")  # Q1: no hours beside phases
    assert len(charts.kinds_for("engine", s)) == 4 <= charts.MAX_CHARTS  # the engine path still prints four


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


# --- Task 7: kit kinds (pricing_bar, kpi_before_after, risk_heatmap, phase_gate, milestone) ------------------------


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "catalog_samples.json"
SAMPLES = json.loads(FIXTURES.read_text(encoding="utf-8"))   # the catalog page's Ridgeline data: PH, MS, RISKS, PRICE, PAY, ROI, GATES, KPI
KPI_PAIRS = [{"metric": "Hours per week on manual data entry", "current": 12, "target": 4, "unit": "hours/week"},
             {"metric": "Days to close the monthly books", "current": 9, "target": 3, "unit": "days"}]
ASSUMPTION = "Current figures from the discovery notes; targets proposed for the end of Phase 1"
RISKS = [{"risk": "Source data quality", "likelihood": "Low", "impact": "Low", "mitigation": "Profile the data in week 1"},
         {"risk": "Stakeholder availability", "likelihood": "Medium", "impact": "High", "mitigation": "Fixed weekly review slot", "owner": "Hoyack"},
         {"risk": "Scope growth", "likelihood": "High", "impact": "High", "mitigation": "Change log reviewed at each gate"},
         {"risk": "Legacy export format", "likelihood": "Medium", "impact": "Medium", "mitigation": "Parser tested on six months of files"},
         {"risk": "Low adoption", "likelihood": "Low", "impact": "High", "mitigation": "Train-the-trainer during the pilot"}]
RATING = {1: "Low", 2: "Low", 3: "Medium", 4: "High", 5: "High"}   # the page's 1–5 scales as the owner's Low / Medium / High (design §5.8 item 3, Q2 = b)
PAGE_RISKS = [{"risk": r["n"], "likelihood": RATING[r["l"]], "impact": RATING[r["i"]], "mitigation": r["mit"], "owner": r["own"]} for r in SAMPLES["RISKS"]]
PHASE_GATES = [{"phase": g["phase"], "weeks": g["weeks"], "exit_criteria": g["exit_criteria"], "gate": g["gate"]} for g in SAMPLES["GATES"]]


def _uneven_schedule():
    ms = [PricingMilestoneEstimate(milestone=n, scope="s", hours=h, estimate=e)
          for n, h, e in (("M1 Discovery", 40, 6000), ("M2 Build", 140, 21000), ("M3 Launch", 60, 9000))]
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=12,
                             total_hours=240, total_budget=36000, milestones=ms)
    return from_pricing_model(model, PaymentTerms(type="deposit_monthly", advance_percent=25))


def _ridgeline_schedule():
    """The page's PRICE components as milestones at $100/h: Discover 18, Build 64, Pilot 22, Scale 16 ($k); 1,200 hours, 16 weeks, $120k."""
    ms = [PricingMilestoneEstimate(milestone=name, scope="s", hours=amount * 10, estimate=amount * 1000) for name, amount in SAMPLES["PRICE"]]
    model = PricingCostModel(billing_rate=100, recommended_weekly_hours=75, weekly_burn=7500, timeline_weeks=16,
                             total_hours=1200, total_budget=120000, milestones=ms)
    return from_pricing_model(model, PaymentTerms(type="deposit_monthly", advance_percent=25))


def test_stacked_spec_shares_sum_to_100() -> None:
    import dataclasses

    spec = data.stacked_spec(_uneven_schedule())
    assert spec["kind"] == "pricing_bar" and spec["height"] == data.STACKED_HEIGHT == 150 and spec["width"] == 624
    assert [p["share"] for p in spec["parts"]] == [17, 58, 25] and sum(p["share"] for p in spec["parts"]) == 100
    assert [p["price_label"] for p in spec["parts"]] == ["$6,000", "$21,000", "$9,000"] and spec["total_label"] == "$36,000"
    assert spec["title"] == "M2 Build is 58% of the $36,000 investment"  # the action title's numbers are the chart's numbers
    assert [p["share"] for p in data.stacked_spec(_schedule())["parts"]] == [34, 33, 33]  # equal parts: the remainder goes first
    # The page's own numbers (A10, "resemble the page"): Build is the largest part of the $120k; the page rounds each share alone
    # (53 %), the largest-remainder shares sum to 100 (54 %), which is why the design pins resemblance to the owner's eye.
    page = data.stacked_spec(_ridgeline_schedule())
    assert [p["label"] for p in page["parts"]] == ["Discover", "Build", "Pilot", "Scale"] and [p["share"] for p in page["parts"]] == [15, 54, 18, 13]
    assert page["title"] == "Build is 54% of the $120,000 investment" and page["total_label"] == "$120,000"
    with pytest.raises(data.ChartOmitted, match="too few milestones"):
        data.stacked_spec(_schedule(milestones=2))
    with pytest.raises(data.ChartOmitted, match="do not add up"):
        data.stacked_spec(dataclasses.replace(_schedule(), total_price=40000.0))
    nine = data.stacked_spec(_schedule(milestones=9))
    assert len(nine["parts"]) == 8 and nine["parts"][-1]["label"] == "Other milestones" and sum(p["share"] for p in nine["parts"]) == 100
    assert not [w for w in UNSAFE if w in json.dumps(spec).lower()]


def test_kpi_spec_prints_assumption() -> None:
    spec = data.kpi_spec(KPI_PAIRS, ASSUMPTION)
    assert spec["kind"] == "kpi_before_after" and spec["assumption"] == ASSUMPTION and ASSUMPTION in spec["alt"]
    assert spec["height"] == data.KPI_HEAD_PX + data.KPI_ROW_PX * 2 == 72 + 30 * 2
    assert [b["target_label"] for b in spec["bars"]] == ["4 hours/week", "3 days"] and spec["bars"][0]["current"] == 12
    assert spec["title"] == "Hours per week on manual data entry moves from 12 to 4 hours/week"
    page = data.kpi_spec([{"metric": k["name"], "current": k["current"], "target": k["target"], "unit": k["unit"]} for k in SAMPLES["KPI"]],
                         "Current values from a two-week time study; targets from comparable deployments.")
    assert len(page["bars"]) == 3 == data.MAX_KPI_PAIRS and page["title"].startswith("Manual hours")   # the page's three pairs fill the quarter
    for bad in ([KPI_PAIRS[0]], KPI_PAIRS * 2):  # fewer than two, more than three (72 + 30 x 3 = 162 px keeps the page's quarter footprint)
        with pytest.raises(data.ChartOmitted):
            data.kpi_spec(bad, ASSUMPTION)
    with pytest.raises(data.ChartOmitted, match="assumption"):
        data.kpi_spec(KPI_PAIRS, "  ")
    with pytest.raises(data.ChartOmitted, match="money saved or ROI"):
        data.kpi_spec([*KPI_PAIRS, {"metric": "Annual savings", "current": 0, "target": 50000, "unit": "$ saved"}], ASSUMPTION)
    assert not [w for w in UNSAFE if w in json.dumps(spec).lower()]


def test_riskmap_spec_positions_3x3() -> None:
    spec = data.riskmap_spec(RISKS)
    assert spec["kind"] == "risk_heatmap" and spec["height"] == data.RISKMAP_HEIGHT == 320 and spec["levels"] == ["Low", "Medium", "High"]
    assert [(p["x"], p["y"]) for p in spec["points"]] == [(0, 0), (1, 2), (2, 2), (1, 1), (0, 2)]  # x likelihood, y impact, 0 = Low
    assert spec["title"] == "1 of 5 risks in the high-likelihood, high-impact corner" and "1 in the high-likelihood" in spec["alt"]
    page = data.riskmap_spec(PAGE_RISKS)   # the page's seven risks: R1 and R3 are its "red zone" (l x i >= 15)
    assert len(page["points"]) == 7 and page["title"] == "2 of 7 risks in the high-likelihood, high-impact corner"
    assert [p["label"] for p in page["points"] if (p["x"], p["y"]) == (2, 2)] == ["NetSuite API rate limits", "Dirty customer master data"]
    with pytest.raises(data.ChartOmitted, match="fewer than five"):   # the register needs five risks too (P23): below five neither risk figure qualifies
        data.riskmap_spec(RISKS[:4])
    with pytest.raises(data.ChartOmitted, match="rating"):
        data.riskmap_spec([*RISKS[:4], {**RISKS[4], "impact": "Severe"}])
    with pytest.raises(data.ChartOmitted, match="more than nine"):
        data.riskmap_spec(RISKS * 2)
    assert not [w for w in UNSAFE if w in json.dumps(spec).lower()]


def test_phase_gate_spec_needs_three_to_six_phases_with_two_criteria() -> None:
    spec = data.phase_gate_spec(PHASE_GATES)
    assert spec["kind"] == "phase_gate" and spec["height"] == data.PHASE_GATE_HEIGHT == 260 and spec["width"] == 624
    assert [p["label"] for p in spec["phases"]] == ["Discover", "Build", "Pilot", "Scale"] and spec["phases"][0]["gate"] == "Design sign-off"
    assert spec["phases"][1]["criteria"] == SAMPLES["GATES"][1]["exit_criteria"] and spec["phases"][0]["weeks"] == 3
    assert spec["title"] == "Each of 4 phases ends at a gate the client signs" == data.PHASE_GATE_TITLE.format(n=4)   # the page's template, filled
    with pytest.raises(data.ChartOmitted, match="fewer than three phases"):
        data.phase_gate_spec(PHASE_GATES[:2])
    with pytest.raises(data.ChartOmitted, match="more than six phases"):
        data.phase_gate_spec(PHASE_GATES * 2)
    with pytest.raises(data.ChartOmitted, match="fewer than two exit criteria"):
        data.phase_gate_spec([*PHASE_GATES[:3], {**PHASE_GATES[3], "exit_criteria": ["Handoff accepted"]}])
    assert not [w for w in UNSAFE if w in json.dumps(spec).lower()]


def test_milestone_spec_from_the_schedule() -> None:
    """A numeric kind: the milestones and their derived end weeks come from the bound schedule, never from the kit."""
    spec = data.milestone_spec(_ridgeline_schedule())
    assert spec["kind"] == "milestone" and spec["height"] == data.MILESTONE_HEIGHT == 150 and spec["weeks"] == 16
    assert [p["label"] for p in spec["points"]] == ["Discover", "Build", "Pilot", "Scale"] and spec["points"][-1]["week"] == 16
    assert [p["week"] for p in spec["points"]] == sorted(p["week"] for p in spec["points"]) and spec["points"][-1]["key"] is True
    assert spec["title"] == "4 checkpoints take the work from Discover to Scale in 16 weeks" == data.MILESTONE_TITLE.format(n=4, start="Discover", end="Scale", weeks="16 weeks")
    with pytest.raises(data.ChartOmitted, match="fewer than three milestones"):
        data.milestone_spec(_schedule(milestones=2))
    assert not [w for w in UNSAFE if w in json.dumps(spec).lower()]


def test_registry_heights_match_the_spec_heights() -> None:
    """P26: layout.registry computes h from the heights the specs draw (data.ROW_PX and the fixed heights). Each rendered kind's
    registry height must equal the spec's own, so drift between the two fails here instead of silently mis-sizing h."""
    from app.services.layout import registry

    view, run = build()
    schedule = _schedule(milestones=4)
    rows_specs = {"phases": (data.phases_spec(schedule), "bars"), "hours": (data.hours_spec(schedule), "bars"),
                  "timeline": (data.timeline_spec(view), "bars"), "heatmap": (data.heatmap_spec(view, run), "rows"),
                  "kpi_before_after": (data.kpi_spec(KPI_PAIRS, ASSUMPTION), "bars")}
    for kind, (spec, rows_key) in rows_specs.items():
        drawn = registry.REGISTRY[kind]
        rows = registry.RowsData(rows=[{}] * len(spec[rows_key])) if kind != "kpi_before_after" else drawn.data_schema.model_validate(
            {"rows": KPI_PAIRS, "assumption": ASSUMPTION})
        assert drawn.height_px(rows) == spec["height"], kind   # head + per x rows, from data.ROW_PX on both sides
        assert registry.ROW_PX[kind] == data.ROW_PX[kind], kind
    fixed = {"pricing_bar": data.stacked_spec(_uneven_schedule()), "milestone": data.milestone_spec(_ridgeline_schedule()),
             "risk_heatmap": data.riskmap_spec(RISKS), "phase_gate": data.phase_gate_spec(PHASE_GATES), "cone": data.cone_spec(view, run)}
    for kind, spec in fixed.items():
        assert registry.REGISTRY[kind].height_px == spec["height"], kind
    assert registry.REGISTRY["investment"].height_px is None   # its drawn height is its caller's (glance 182 px, Pricing 300 px)


def test_max_charts_copy_says_five() -> None:
    import os

    assert charts.MAX_CHARTS == 5  # the layout budget of spec §5.3 (eight above 30 pages lives in layout/holes.py: LIMITS)
    repo = Path(__file__).resolve().parents[2]
    source = repo / "frontend" / "src" / "main.tsx"
    bundle = sorted(Path(os.environ.get("FRONTEND_DIST", repo / "frontend" / "dist")).glob("assets/*.js"))
    texts = [source.read_text(encoding="utf-8")] if source.exists() else [p.read_text(encoding="utf-8", errors="replace") for p in bundle]
    if not texts:
        pytest.skip("no frontend source or built bundle to read")  # the gate image has the bundle at $FRONTEND_DIST
    joined = "\n".join(texts)
    assert "up to five charts" in joined and "up to four charts" not in joined


def test_upwork_safe_mask_covers_the_full_label(monkeypatch) -> None:
    """F4: masking covers the full labels before the builders print them whole and drawings fit words. Schedule kinds through resolve and resolve_kit, and the Gov/engine timeline."""
    from types import SimpleNamespace

    from app.services.charts import render
    from app.services.document_service import _upwork_safe_text

    def mask(text):
        return _upwork_safe_text(text, SimpleNamespace(upwork_safe=True), None)

    email = "support@acmehealth.com"
    label = f"Migrate shared inbox {email} to Zendesk"   # the cut at 40 ends inside the address: "...support@acmehealth."
    assert len(label) > 40 and mask(label[:40]) == label[:40]
    ms = [PricingMilestoneEstimate(milestone=label if i == 0 else f"M{i + 1}", scope="s", hours=80, estimate=12000) for i in range(3)]
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=12,
                             total_hours=240, total_budget=36000, milestones=ms)
    schedule = from_pricing_model(model, PaymentTerms(type="deposit_monthly", advance_percent=20))
    assert any(email in p.label for p in schedule.phases)
    seen: list[dict] = []

    def spy(spec, cache_dir=None):
        seen.append(spec)
        raise data.ChartOmitted("spy")

    monkeypatch.setattr(render, "render_chart", spy)
    charts.resolve(schedule=schedule, kinds=("phases", "hours"), mask=mask)
    charts.resolve_kit([SimpleNamespace(kind="pricing_bar", rows=None, assumption=None),
                        SimpleNamespace(kind="milestone", rows=None, assumption=None)], schedule, mask=mask)
    view, run = build()
    first = view.milestones[0]
    view = view.model_copy(update={"milestones": [{**first, "label": label}, *view.milestones[1:]]})
    charts.resolve(view, run, kinds=("timeline",), mask=mask)
    assert [spec["kind"] for spec in seen] == ["phases", "hours", "pricing_bar", "milestone", "timeline"]
    for spec in seen:
        printed = json.dumps(spec)
        assert "acmehealth" not in printed and "support@" not in printed, spec["kind"]
        assert "##########" not in printed, spec["kind"]


def test_stacked_spec_takes_a_height_and_redraw_kit_draws_through_render(monkeypatch) -> None:
    """§3.9 item 1: the pricing bar is drawn at the height its hole asks for; redraw_kit is the hook's chart-package half."""
    from app.services.charts import render

    s = _uneven_schedule()
    assert data.stacked_spec(s)["height"] == data.STACKED_HEIGHT == 150
    tall = data.stacked_spec(s, height=400)
    assert tall["height"] == 400 and {k: v for k, v in tall.items() if k != "height"} == {k: v for k, v in data.stacked_spec(s).items() if k != "height"}
    seen: list[dict] = []
    monkeypatch.setattr(render, "render_chart", lambda spec, cache_dir=None: seen.append(spec) or "image")
    assert charts.redraw_kit("pricing_bar", s, height=400, mask=lambda text: text.replace("M2", "##")) == "image"
    assert seen[0]["height"] == 400 and seen[0]["title"].startswith("## Build")   # masked like resolve_kit
    assert charts.redraw_kit("milestone", s, height=400) is None                   # not a stretchable kind
    assert charts.redraw_kit("pricing_bar", None, height=400) is None              # no schedule
    assert charts.redraw_kit("pricing_bar", _schedule(milestones=2), height=400) is None   # ChartOmitted becomes None
    assert set(charts.STRETCH_BUILDERS) == {"pricing_bar"}


LONG = "2. Complete inventory, ownership and risk tiering per site"   # 58 characters with the writer's "N. " (Alder Peak's shape)


def _named(names, prices, terms=PaymentTerms(type="deposit_monthly", advance_percent=20)):
    ms = [PricingMilestoneEstimate(milestone=n, scope="s", hours=p / 150, estimate=p) for n, p in zip(names, prices)]
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=12,
                             total_hours=sum(p / 150 for p in prices), total_budget=sum(prices), milestones=ms)
    return from_pricing_model(model, terms)


def test_short_and_labels_reach_the_specs_whole() -> None:
    """§3.3: no builder cuts a label; _short (phase_gate's 30/60 only) cuts at a word and appends '…'."""
    assert len(LONG) == 58
    s = _named(["1. Discovery", LONG, "3. Pilot rollout"], [3000, 6000, 3000])
    assert data.phases_spec(s)["bars"][1]["label"] == LONG == data.hours_spec(s)["bars"][1]["label"]
    assert data.stacked_spec(s)["parts"][1]["label"] == LONG == data.milestone_spec(s)["points"][1]["label"]
    assert data.stacked_spec(s)["title"] == "Complete inventory, ownership and risk tiering per site is 50% of the $12,000 investment"
    assert data.milestone_spec(s)["title"] == "3 checkpoints take the work from Discovery to Pilot rollout in 12 weeks"
    assert data.kpi_spec([{**KPI_PAIRS[0], "metric": LONG}, KPI_PAIRS[1]], ASSUMPTION)["bars"][0]["label"] == LONG
    assert data.riskmap_spec([{**RISKS[0], "risk": LONG}, *RISKS[1:]])["points"][0]["label"] == LONG
    assert data._short("Complete inventory, ownership and risk tiering", 30) == "Complete inventory, ownership…"
    assert data._short("Supercalifragilisticexpialidocious", 10) == "Supercali…" and data._short("Discover", 30) == "Discover"
    gate = data.phase_gate_spec([{**PHASE_GATES[0], "phase": "Discovery and stakeholder alignment workshop"}, *PHASE_GATES[1:]])
    assert gate["phases"][0]["label"] == "Discovery and stakeholder…"


def test_pricing_bar_title_names_ties_and_drops_the_number() -> None:
    """§3.9 item 2: a tie at the printed (whole) percent names both, three or more are counted; the "N. " goes from titles and alt,
    never from the legend (it matches the Pricing table)."""
    two = _named(["1. Discovery", "2. Build and integration", "3. Pilot rollout", "4. Handover"], [3000, 4500, 4500, 3000])
    spec = data.stacked_spec(two)
    assert spec["title"] == "Build and integration and Pilot rollout are each 30% of the $15,000 investment"
    assert spec["alt"] == "4 parts of the $15,000 investment; Build and integration and Pilot rollout are the largest at 30% each, $4,500 each."
    three = _named(["1. Discovery", "2. Build", "3. Pilot", "4. Handover"], [3000, 3000, 3000, 1000])
    assert data.stacked_spec(three)["title"] == "3 milestones are each 30% of the $10,000 investment"
    one = _named(["1. Discovery", "2. Repair inventory and online-order sync", "3. Launch"], [3000, 9000, 3000])
    spec = data.stacked_spec(one)
    assert spec["title"] == "Repair inventory and online-order sync is 60% of the $15,000 investment"
    assert spec["parts"][1]["label"] == "2. Repair inventory and online-order sync"
    assert spec["alt"] == "3 parts of the $15,000 investment; Repair inventory and online-order sync is the largest at 60%, $9,000."
    assert data._title_label("M3: Launch") == data._title_label("C) Launch") == data._title_label("  3) Launch") == "Launch"
    assert data._title_label("3D printing pilot") == "3D printing pilot" and data._title_label("M2 Build") == "M2 Build"
    assert data.stacked_spec(_uneven_schedule())["title"] == "M2 Build is 58% of the $36,000 investment"   # unchanged
    for s in (two, three, one):
        for built in (data.stacked_spec(s), data.milestone_spec(s), data.phases_spec(s), data.hours_spec(s)):
            assert not re.match(r"^\d+\. ", built["title"]) and not re.search(r"(?:^|; | from | to )\d+\. ", built["alt"]), built["kind"]


def _invoiced(rows, total):
    """The model-basis schedule of _schedule() with these invoices (label, week, amount) and total."""
    from app.services.engagement import EngagementSchedule, Invoice

    invoices, running = [], 0.0
    for label, week, amount in rows:
        running += amount
        invoices.append(Invoice(label, week, None, amount, running))
    return EngagementSchedule(**{**_schedule().__dict__, "invoices": invoices, "total_price": total})


def test_investment_spec_prints_the_table_amounts_and_payment_title() -> None:
    """§3.9 items 4-5: the amounts are the glance table's own strings ($7,350, never $7.3k), every bar has its share (summing to
    100), its when and its trigger; the title is the action title of the payment schedule."""
    s = _invoiced([("Deposit", 0.0, 7350.0), ("Month 1", 4.345, 22811.25), ("Final", 12.0, 6588.75)], 36750.0)
    spec = data.investment_spec(s)
    assert [p["amount_label"] for p in spec["points"]] == ["$7,350", "$22,811.25", "$6,588.75"] and spec["total_label"] == "$36,750"
    assert [p["share"] for p in spec["points"]] == [20, 62, 18]
    assert [p["when_label"] for p in spec["points"]] == ["Kickoff", "Month 1", "Week 12"]
    assert [p["trigger"] for p in spec["points"]] == ["Deposit", "Monthly invoice", "Final"]
    assert spec["holdback"] is True and spec["title"] == "18% of the fee is invoiced at the final invoice"
    assert spec["caption"] == data.INVESTMENT_CAPTION and spec["points"][-1]["cumulative"] == 36750.0
    assert spec["alt"] == "3 invoices totalling $36,750, the first of $7,350 and the last of $6,588.75."
    assert data.investment_spec(_invoiced([("Deposit", 0.0, 13300.0), ("Month 1", 4.345, 26600.0), ("Final", 12.0, 26600.0)],
                                          66500.0))["total_label"] == "$66,500"
    net = data.investment_spec(_invoiced([("Deposit", 0.0, 3000.0), ("M1 acceptance", 4.0, 5000.0), ("M2 acceptance", 8.0, 7000.0)], 15000.0))
    assert net["holdback"] is False and net["title"] == "3 payments; the largest, M2 acceptance, is 47% of the fee"
    done = data.investment_spec(_invoiced([("Deposit", 0.0, 2000.0), ("Substantial completion", 12.0, 8000.0)], 10000.0))
    assert done["title"] == "80% of the fee is invoiced at substantial completion"
    escrow = data.investment_spec(_invoiced([("M1 advance", 0.0, 1000.0), ("M1 balance", 6.0, 4000.0)], 5000.0))
    assert escrow["holdback"] is True and escrow["title"] == "80% of the fee is invoiced at the M1 balance"


def test_investment_spec_collapses_many_monthly_invoices() -> None:
    """§3.9 item 5: more than eight monthly invoices collapse as the glance table does (engagement._hidden_months)."""
    rows = [("Deposit", 0.0, 2000.0), *[(f"Month {m}", 4.345 * m, 1000.0) for m in range(1, 11)], ("Final", 48.0, 500.0)]
    spec = data.investment_spec(_invoiced(rows, 12500.0))
    assert [p["trigger"] for p in spec["points"]] == ["Deposit", "Monthly invoice", "9 more monthly invoices", "Final"]
    assert [p["amount_label"] for p in spec["points"]] == ["$2,000", "$1,000", "$9,000", "$500"]
    assert spec["points"][2]["when_label"] == "…" and [p["share"] for p in spec["points"]] == [16, 8, 72, 4]
    assert spec["title"] == "4% of the fee is invoiced at the final invoice" and spec["alt"].startswith("12 invoices totalling $12,500")
    assert spec["caption"] == "Bars show invoice amounts and fee shares; some combine monthly invoices."
    eight = [("Deposit", 0.0, 2000.0), *[(f"Month {m}", 4.345 * m, 1000.0) for m in range(1, 9)], ("Final", 40.0, 500.0)]
    assert len(data.investment_spec(_invoiced(eight, 10500.0))["points"]) == 10   # eight monthly invoices print as they are
    assert data.investment_spec(_invoiced(eight, 10500.0))["caption"] == data.INVESTMENT_CAPTION


@pytest.mark.parametrize("names, amounts, title, pct", [
    (["1. Build", "2. Pilot", "3. Handover"], [4000, 3990, 2010],
     "Build and Pilot are each 40% of the $10,000 investment", 40),
    (["1. Build", "2. Pilot", "3. Handover", "4. Close"], [3000, 2990, 3010, 1000],
     "3 milestones are each 30% of the $10,000 investment", 30),
])
def test_rounded_tie_does_not_claim_unequal_amounts_each(names, amounts, title, pct) -> None:
    spec = data.stacked_spec(_named(names, amounts))
    assert spec["title"] == title
    assert not re.search(r"\$[\d,.]+ each", spec["alt"])
    assert f"{pct}% each" in spec["alt"]


@pytest.mark.parametrize("basis", ["model", "engine"])
def test_chart_money_matches_each_basis_table(basis) -> None:
    from dataclasses import replace
    from app.services.engagement import _invoice_money, _price

    schedule = _named(["1. Discover", "2. Build", "3. Launch"], [3000.25, 4000.50, 2999.25])
    schedule = replace(schedule, basis=basis, start_date=date(2026, 1, 1),
                       invoices=[replace(i, date=date(2026, 1, 1)) for i in schedule.invoices])
    stacked = data.stacked_spec(schedule)
    payments = data.investment_spec(schedule)
    assert stacked["total_label"] == payments["total_label"] == _price(schedule, schedule.total_price)
    assert [p["price_label"] for p in stacked["parts"]] == [_price(schedule, p.price) for p in schedule.phases]
    assert [p["amount_label"] for p in payments["points"]] == [_invoice_money(schedule, i.amount) for i in schedule.invoices]


def test_phases_spec_planned_keeps_overlaps_caption_and_band() -> None:
    from tests.test_engagement_schedule import ALDER_WEEKS, BLACKOUT, START, alder

    spec = data.phases_spec(from_pricing_model(alder(start_date=START, blackouts=[BLACKOUT]), None))
    assert [(b["begin"], b["end"]) for b in spec["bars"]] == ALDER_WEEKS and spec["total_weeks"] == 16
    assert spec["caption"] == data.PLANNED_CAPTION == "Bars show each milestone's planned weeks; overlapping bars run in parallel."
    assert spec["bands"] == [{"start": 4.8, "end": 7.0, "label": "Blackout"}]
    assert [b["weeks_label"] for b in spec["bars"]] == ["1w", "5w", "10w", "13w", "7w"]
    assert [b["final"] for b in spec["bars"]] == [False, False, False, False, True]


def test_phases_spec_derived_keeps_todays_caption() -> None:
    spec = data.phases_spec(_schedule())
    assert spec["caption"] == data.DERIVED_CAPTION == ("Each bar runs from the end of the previous milestone to that milestone's "
                                                       "estimated completion.")
    assert spec["bands"] == [] and [b["weeks_label"] for b in spec["bars"]] == ["4w", "4w", "4w"]
    assert [b["final"] for b in spec["bars"]] == [False, False, True]


def test_kinds_for_never_pairs_hours_with_phases() -> None:
    from app.services import charts

    for milestones in (2, 3, 6):
        kinds = charts.kinds_for("model", _schedule(milestones=milestones))
        assert "phases" in kinds and "hours" not in kinds


def test_a_contact_in_a_phase_label_omits_the_schedule_charts(monkeypatch):
    from types import SimpleNamespace
    from app.services.charts import render
    import app.services.document_service as docs
    from app.services.layout.repair import TEXT_RULE

    milestones = [PricingMilestoneEstimate(milestone="Mail support@acmehealth.com" if i == 0 else f"M{i + 1}",
                                           scope="s", hours=80, estimate=12000) for i in range(3)]
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=12,
                             total_hours=240, total_budget=36000, milestones=milestones)
    schedule = from_pricing_model(model, PaymentTerms(type="deposit_monthly", advance_percent=20))
    monkeypatch.setattr(render, "render_chart", lambda spec, cache_dir=None: SimpleNamespace(kind=spec["kind"]))
    mask = docs._chart_mask(SimpleNamespace(upwork_safe=True), None)
    assert charts.resolve(schedule=schedule, kinds=("phases", "hours"), mask=mask) == {
        "images": {}, "omitted": [("phases", TEXT_RULE), ("hours", TEXT_RULE)]}
    kit = charts.resolve_kit([SimpleNamespace(kind="pricing_bar", rows=None, assumption=None)], schedule, mask=mask)
    assert kit["images"] == {} and kit["omitted"] == [("pricing_bar", TEXT_RULE)]


@pytest.mark.parametrize("contaminated", ["view", "schedule"])
def test_contact_source_omissions_do_not_poison_independent_charts(monkeypatch, contaminated):
    from dataclasses import replace
    from types import SimpleNamespace
    from app.services.charts import render
    import app.services.document_service as docs
    from app.services.layout.repair import TEXT_RULE

    schedule = _uneven_schedule()
    view, run = build()
    if contaminated == "view":
        view = view.model_copy(update={"milestones": [{**view.milestones[0], "label": "Mail pat@golden.example"}, *view.milestones[1:]]})
        omitted, kept = "timeline", "phases"
    else:
        schedule = replace(schedule, phases=[replace(schedule.phases[0], label="Mail pat@golden.example"), *schedule.phases[1:]])
        omitted, kept = "phases", "timeline"
    mask = docs._chart_mask(SimpleNamespace(upwork_safe=True), None)
    monkeypatch.setattr(render, "render_chart", lambda spec, cache_dir=None: SimpleNamespace(kind=spec["kind"]))
    result = charts.resolve(view, run, schedule=schedule, kinds=("timeline", "phases"), mask=mask)
    assert set(result["images"]) == {kept} and result["omitted"] == [(omitted, TEXT_RULE)]
    if contaminated == "schedule":
        kit = charts.resolve_kit([SimpleNamespace(kind="pricing_bar", rows=None, assumption=None),
                                  SimpleNamespace(kind="kpi_before_after", rows=KPI_PAIRS, assumption=ASSUMPTION)], schedule, mask=mask)
        assert set(kit["images"]) == {"kpi_before_after"} and kit["omitted"] == [("pricing_bar", TEXT_RULE)]
