"""Phase 3 quote percentiles and uncertainty semantics beyond the engine-run pipeline."""
import json
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.models.engine_run import EngineRun
from app.services import charts
from app.services import engine_pricing_render as render
from app.services.adversarial.packet import engine_offer_evidence
from app.services.charts import data as chart_data
from app.services.engagement import from_offer_view
from app.services.engine_pricing import OfferView, _view, bind_gov, bind_standard, engine_offer_view
from app.services.engine_runs import service
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import QuotePolicy
from tests.engine_run_fixtures import offer_view
from tests.test_mixed_pipeline import mixed_input
from tests.test_mixed_risk import risk_model
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401
from tests.test_gov import generate, seed, session  # noqa: F401

EXPECTED_HOURS = {50: "1003.8", 80: "1582.5"}


def phase3_offer(percentile, *, risk=None):
    updates = {"quote_policy": QuotePolicy(percentile=percentile)}
    if risk is not None:
        updates["risk_model"] = risk
    inputs = mixed_input().model_copy(update=updates)
    result = run_engines(inputs)
    assert result.status == "complete", result.reason
    run = EngineRun(
        proposal_id=uuid4(), status=result.status, inputs_json=inputs.model_dump_json(),
        outputs_json=json.dumps(result.outputs), versions_json="{}", adopted=True,
    )
    client = result.outputs["client"]
    view = _view(run, next(row for row in client["menu"] if row["row_id"] == "R1@30"), client)
    return view, run


@pytest.mark.parametrize("percentile", [50, 80])
def test_offer_render_schedule_evidence_and_charts_use_selected_percentile(percentile):
    view, run = phase3_offer(percentile)
    selected = EXPECTED_HOURS[percentile]
    selected_key = f"P{percentile}"
    assert view.priced_percentile == percentile
    assert view.hours[selected_key] == selected and view.hours["P70"] == "1333.0"

    table = render.milestone_table(view, {})
    total = next(line for line in table.splitlines() if line.startswith("| Total |"))
    assert f"| Total | | {render.hours(selected)} |" in total
    for text in (render.standard_pricing(view, {}, "Terms."), render.gov_content(view, "Terms.")):
        assert f"modeled P{percentile}" in text
        assert "70%, priced" not in text and "70th-percentile" not in text
        assert "measured confidence" not in text.lower()

    schedule = from_offer_view(view, None)
    assert schedule is not None and schedule.total_hours == float(selected)
    assert schedule.weekly_hours == float(selected) / schedule.timeline_weeks

    evidence = engine_offer_evidence(view)
    effort = evidence["estimated_effort_hours"]
    assert effort[f"P{percentile} (modeled, priced)"] == render.hours(selected)
    assert "P70 (priced)" not in effort
    assert effort["P70"] == "1,333.0"

    cone = chart_data.cone_spec(view, run)
    assert cone["priced"] == percentile and f"modeled P{percentile}" in cone["caption"]
    assert next(point for point in cone["points"] if point["p"] == percentile)["date"] == view.row["end_date"]
    heatmap = chart_data.heatmap_spec(view, run)
    assert f"modeled P{percentile}" in heatmap["alt"]
    assert "measured coverage is not assessed" in heatmap["caption"]
    offer = next(row for row in heatmap["rows"] if row["offer"])
    end = date.fromisoformat(view.row["end_date"])
    month = next(index for index, value in enumerate(heatmap["months"]) if date.fromisoformat(value["end"]) >= end)
    assert offer["cells"][month] >= percentile / 100
    assert chart_data.timeline_spec(view)["final"] == view.row["end_date"]


@pytest.mark.parametrize("percentile", [50, 80])
def test_bind_standard_uses_selected_percentile_everywhere(bound, percentile):
    http, session, proposal, draft, tmp_path = bound
    inputs = mixed_input().model_copy(update={"quote_policy": QuotePolicy(percentile=percentile)})
    run = service.create_run(session, proposal.id, inputs)
    assert run.status == "complete", run.reason
    service.adopt(session, proposal.id, run.id)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    session.refresh(proposal)

    view = engine_offer_view(session, proposal)
    assert view is not None and view.priced_percentile == percentile
    bound_draft = bind_standard(session, proposal, draft)
    selected = EXPECTED_HOURS[percentile]
    assert bound_draft.pricing_model.total_hours == float(selected)
    for text in (bound_draft.pricing, bound_draft.engine_contract["fees"]):
        total = next(line for line in text.splitlines() if line.startswith("| Total |"))
        assert f"| Total | | {render.hours(selected)} |" in total
    assert f"modeled P{percentile}" in bound_draft.pricing
    assert "70%, priced" not in bound_draft.pricing and "70th-percentile" not in bound_draft.pricing


def test_monte_carlo_charts_explicitly_omit_legacy_cone_and_heatmap_without_calling_cdf(monkeypatch):
    view, run = phase3_offer(80, risk=risk_model())
    assert run.outputs["uncertainty"]["method"] == "monte_carlo"
    calls = []
    monkeypatch.setattr(chart_data, "multiplier", lambda *args: calls.append("multiplier"))
    monkeypatch.setattr(chart_data, "effort_cdf", lambda *args: calls.append("effort_cdf"))
    monkeypatch.setattr(charts.render, "render_chart", lambda spec, cache_dir=None: spec)

    resolved = charts.resolve(view, run)
    assert set(resolved["images"]) == {"timeline"}
    assert resolved["omitted"] == [
        ("heatmap", chart_data.MONTE_CARLO_CONE_OMISSION),
        ("cone", chart_data.MONTE_CARLO_CONE_OMISSION),
    ]
    assert calls == []
    serialized = json.dumps(resolved)
    assert "line_samples" not in serialized and "total_samples" not in serialized


def test_default_p70_offer_view_and_wording_remain_legacy_compatible():
    legacy_payload = offer_view().model_dump()
    legacy_payload.pop("priced_percentile", None)
    legacy = OfferView.model_validate(legacy_payload)
    assert legacy.priced_percentile == 70

    view = offer_view()
    hours = view.hours
    assert render.effort_range(view) == (
        f"Estimated effort: {render.hours(hours['P50'])} hours (50%), {render.hours(hours['P70'])} hours (70%, priced), "
        f"{render.hours(hours['P80'])} hours (80%). {render.EFFORT_NOTE}"
    )
    evidence = engine_offer_evidence(view)["estimated_effort_hours"]
    assert list(evidence) == ["P50", "P70 (priced)", "P80"]
    assert evidence["P70 (priced)"] == render.hours(hours["P70"])



def test_phase3_default_p70_offer_documents_evidence_and_charts_use_modeled_semantics():
    view, run = phase3_offer(70)
    assert view.priced_percentile == 70 and view.phase3 is True
    assert view.hours["P70"] == "1333.0"

    for text in (render.standard_pricing(view, {}, "Terms."), render.gov_content(view, "Terms.")):
        assert "modeled P70" in text
        assert "Calibration is not validated; measured coverage is not assessed." in text
        assert "calibrated sizing" not in text and "70th-percentile" not in text and "70%, priced" not in text

    evidence = engine_offer_evidence(view)
    assert list(evidence["estimated_effort_hours"]) == ["P50", "P70 (modeled, priced)", "P80"]
    assert evidence["estimated_effort_hours"]["P70 (modeled, priced)"] == "1,333.0"
    assert evidence["uncertainty"] == {
        "quote": "modeled P70", "calibration": "not_validated", "measured_coverage": "not_assessed",
    }

    cone = chart_data.cone_spec(view, run)
    assert "modeled P70" in cone["caption"] and "modeled P70 is priced" in cone["alt"]
    assert "Calibration is not validated; measured coverage is not assessed." in cone["caption"]
    heatmap = chart_data.heatmap_spec(view, run)
    assert heatmap["title"] == "Modeled probability of finishing by each month, by team size"
    assert "modeled P70" in heatmap["alt"]
    assert "Calibration is not validated; measured coverage is not assessed." in heatmap["caption"]


def test_phase3_default_p70_standard_binding_uses_modeled_semantics(bound):
    http, session, proposal, draft, tmp_path = bound
    run = service.create_run(session, proposal.id, mixed_input().model_copy(update={"quote_policy": QuotePolicy()}))
    assert run.status == "complete", run.reason
    service.adopt(session, proposal.id, run.id)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    session.refresh(proposal)

    bound_draft = bind_standard(session, proposal, draft)
    assert bound_draft.pricing_model.total_hours == 1333.0
    assert "modeled P70" in bound_draft.pricing
    assert "Calibration is not validated; measured coverage is not assessed." in bound_draft.pricing
    assert "calibrated sizing" not in bound_draft.pricing and "70th-percentile" not in bound_draft.pricing


def test_phase3_default_p70_gov_binding_uses_modeled_semantics(session):
    proposal = seed(session, context=False)
    _, draft = generate(session, proposal)
    run = service.create_run(session, proposal.id, mixed_input().model_copy(update={"quote_policy": QuotePolicy()}))
    assert run.status == "complete", run.reason
    service.adopt(session, proposal.id, run.id)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    session.refresh(proposal)

    bound_draft = bind_gov(session, proposal, draft)
    price = next(section for section in bound_draft.sections if section.id == "price_cost")
    assert "modeled P70" in price.content
    assert "Calibration is not validated; measured coverage is not assessed." in price.content
    assert "calibrated sizing" not in price.content and "70th-percentile" not in price.content
