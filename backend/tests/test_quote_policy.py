"""Versioned P50/P70/P80 quote selection across the mixed pipeline."""
import hashlib
from datetime import date
from decimal import Decimal as D

import pytest

from app.estimation.canonical import canonical_json
from app.estimation.methods.packages import LaborCostBasis
from app.services.engine_runs.calendar import end_date
from app.services.engine_runs.pipeline import priced_percentile, run_engines
from app.services.engine_runs.schemas import QuotePolicy
from tests.fixtures.estimation.pilots import mixed_feature_implementation
from tests.test_mixed_estimate import delivery_package
from tests.test_mixed_pipeline import mixed_input

RATES = LaborCostBasis(rates={
    "project_management": D("60"), "senior": D("90"), "engineer_qa": D("70"), "devops": D("80"),
})


def quoted(percentile=None, *, target_date=date(2027, 12, 31), packages=None):
    values = {
        "labor_cost": RATES,
        "capacity": mixed_input().capacity.model_copy(update={
            "resources_min": 1, "resources_max": 1, "target_date": target_date,
        }),
    }
    if percentile == "default":
        values["quote_policy"] = QuotePolicy()
    elif percentile is not None:
        values["quote_policy"] = QuotePolicy(percentile=percentile)
    if packages is not None:
        values["packages"] = packages
    data = mixed_input(packages).model_copy(update=values)
    result = run_engines(data)
    assert result.status == "complete", result.reason
    return result.outputs


def first_priced(outputs):
    return next(row for row in outputs["client"]["menu"] if row["priced"])


def economics(outputs):
    return next(row for row in outputs["internal"]["economics"] if row["row_id"] == first_priced(outputs)["row_id"])


def test_priced_percentile_defaults_and_explicit_policy():
    assert priced_percentile(mixed_input()) == 70
    assert priced_percentile(mixed_input().model_copy(update={"quote_policy": QuotePolicy()})) == 70
    for percentile in (50, 70, 80):
        data = mixed_input().model_copy(update={"quote_policy": QuotePolicy(percentile=percentile)})
        assert priced_percentile(data) == percentile


@pytest.mark.parametrize("percentile", [50, 70, 80])
def test_selected_percentile_drives_client_lines_milestones_and_critical_path(percentile):
    outputs = quoted(percentile)
    estimate = outputs["estimate"]
    client = outputs["client"]
    selected_hours = D(estimate["hours"][f"P{percentile}"])
    assert client["priced_percentile"] == percentile
    assert client["percentile_label"] == f"modeled P{percentile}"
    assert sum((D(row["hours"]) for row in client["requirements"]), D(0)) == selected_hours
    assert sum((D(milestone["hours"]) for milestone in client["milestones"]), D(0)) == selected_hours
    assert client["uncertainty"]["modeled_percentile"] == percentile
    assert client["uncertainty"]["measured_coverage"] == "not_assessed"
    assert outputs["critical_path"]["hours"] == client["critical_path"]["hours"]
    assert D(outputs["critical_path"]["hours"]) <= selected_hours
    assert "confidence" not in str(client).lower()


def test_p50_p70_p80_change_fees_schedule_target_and_economics_consistently():
    p70 = quoted(70)
    boundary = date.fromisoformat(p70["client"]["target"]["chain_end"])
    outputs = {percentile: quoted(percentile, target_date=boundary) for percentile in (50, 70, 80)}
    rows = {percentile: first_priced(value) for percentile, value in outputs.items()}
    assert D(rows[50]["billed_hours"]) < D(rows[70]["billed_hours"]) < D(rows[80]["billed_hours"])
    assert D(rows[50]["fee"]) < D(rows[70]["fee"]) < D(rows[80]["fee"])
    assert D(outputs[50]["critical_path"]["hours"]) < D(outputs[70]["critical_path"]["hours"]) < D(outputs[80]["critical_path"]["hours"])
    assert D(rows[50]["weeks"]) <= D(rows[70]["weeks"]) <= D(rows[80]["weeks"])
    assert rows[50]["end_date"] <= rows[70]["end_date"] <= rows[80]["end_date"]
    for percentile, value in outputs.items():
        expected_chain_end = end_date(
            date(2026, 11, 2), D(value["critical_path"]["hours"]) / D(30), frozenset(),
        ).isoformat()
        assert value["client"]["target"]["chain_end"] == expected_chain_end
        internal = economics(value)
        assert internal["priced_percentile"] == percentile
        assert D(internal["price"]) == D(rows[percentile]["fee"])
        assert D(internal["labor"]["total"]) > 0
    assert outputs[50]["client"]["target"]["chain_end"] <= boundary.isoformat()
    assert outputs[70]["client"]["target"]["chain_end"] == boundary.isoformat()
    assert outputs[80]["client"]["target"]["chain_end"] > boundary.isoformat()
    assert outputs[50]["client"]["target"]["verdict"] in ("met", "not_met_offered")
    assert outputs[70]["client"]["target"]["verdict"] in ("met", "not_met_offered")
    assert outputs[80]["client"]["target"]["verdict"] == "not_achievable"
    assert D(economics(outputs[50])["labor"]["total"]) < D(economics(outputs[70])["labor"]["total"])
    assert D(economics(outputs[70])["labor"]["total"]) < D(economics(outputs[80])["labor"]["total"])


def test_default_phase3_policy_matches_explicit_p70_and_historical_runs_stay_p70():
    historical = quoted()
    default = quoted("default")
    explicit = quoted(70)
    assert historical["client"]["priced_percentile"] == 70
    assert default["client"]["priced_percentile"] == explicit["client"]["priced_percentile"] == 70
    for key in ("critical_path", "schedule"):
        assert default[key] == explicit[key]
    assert default["client"]["menu"] == explicit["client"]["menu"]
    assert default["client"]["milestones"] == explicit["client"]["milestones"]
    assert economics(default) == economics(explicit)


def test_schedule_waits_never_change_selected_effort_or_price():
    packages = mixed_input().packages
    waiting = [package if package.package_id != "WP-002" else delivery_package(wait_weeks=D(5)) for package in packages]
    plain = quoted(80, packages=list(packages))
    delayed = quoted(80, packages=waiting)
    assert delayed["estimate"]["hours"] == plain["estimate"]["hours"]
    assert delayed["critical_path"] == plain["critical_path"]
    assert first_priced(delayed)["fee"] == first_priced(plain)["fee"]
    assert first_priced(delayed)["billed_hours"] == first_priced(plain)["billed_hours"]
    assert delayed["schedule"]["waits"] == {"WP-002": "5"}
    assert delayed["schedule"]["percentile"] == 80
    assert D(first_priced(delayed)["elapsed_weeks"]) >= D(first_priced(plain)["elapsed_weeks"])


def test_phase2_feature_output_bytes_remain_unchanged():
    result = run_engines(mixed_feature_implementation())
    assert result.status == "complete", result.reason
    assert hashlib.sha256(canonical_json(result.outputs).encode()).hexdigest() == (
        "1868065682703223d29bab477f8b75cc5ee5e7be388f4fde245c06feedca788d"
    )
    assert not {"ai", "uncertainty", "risk"} & set(result.outputs)
    assert "percentile_label" not in result.outputs["client"]
