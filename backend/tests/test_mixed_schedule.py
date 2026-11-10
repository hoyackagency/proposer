"""Schedule foundations on mixed runs (SCH-01): package waits, role availability and target-date honesty."""
from datetime import date, timedelta
from decimal import Decimal as D

from app.services.engine_runs.critical_path import wait_aware_chain
from app.services.engine_runs.pipeline import run_engines
from tests.test_mixed_estimate import delivery_package, security_package, sfp_package
from tests.test_mixed_pipeline import mixed_input


def with_capacity(inputs, **changes):
    return inputs.model_copy(update={"capacity": inputs.capacity.model_copy(update=changes)})


def chained(wait=0):
    return [sfp_package(), delivery_package(depends_on=["WP-003"], wait_weeks=D(wait)), security_package(depends_on=["R-001"])]


def priced(out):
    return [r for r in out["client"]["menu"] if r["priced"]]


def test_wait_aware_chain_weights():
    weeks, chain = wait_aware_chain({"A": D(60), "B": D(30)}, {"B": D(3)}, {"B": ["A"]}, D(30))
    assert (weeks, chain) == (D(6), ["A", "B"])


def test_waits_extend_end_date():
    plain = run_engines(mixed_input(chained(0)))
    waited = run_engines(mixed_input(chained(3)))
    assert plain.status == waited.status == "complete"
    assert plain.outputs["estimate"]["hours"] == waited.outputs["estimate"]["hours"]
    assert waited.outputs["schedule"]["waits"] == {"WP-002": "3"}
    assert waited.outputs["schedule"]["chain"] == ["R-001", "WP-003", "WP-002"]
    moved = [(a, b) for a, b in zip(priced(plain.outputs), priced(waited.outputs)) if b["waits_extend"]]
    assert moved
    for a, b in moved:
        assert b["end_date"] > a["end_date"] and D(b["elapsed_weeks"]) > D(a["elapsed_weeks"])
        assert a["fee"] == b["fee"] and a["invoices"] == b["invoices"]
    assert all(r["waits_extend"] is False for r in priced(plain.outputs))


def test_target_date_never_changes_hours():
    base = mixed_input()
    free = run_engines(base)
    tight = run_engines(with_capacity(base, target_date=date(2000, 1, 1)))
    assert tight.outputs["estimate"]["hours"] == free.outputs["estimate"]["hours"]
    assert tight.outputs["client"]["target"]["verdict"] in ("not_achievable", "not_met_offered")
    assert tight.outputs["client"]["recommended"] is None


def test_wait_moves_the_target_verdict():
    base = with_capacity(mixed_input(chained(0)), start_date=date(2027, 1, 4))
    free = run_engines(base).outputs
    finish = min(date.fromisoformat(r["end_date"]) for r in priced(free) if r["selectable"])
    on_time = run_engines(with_capacity(base, target_date=finish)).outputs
    assert on_time["client"]["target"]["verdict"] == "met" and on_time["client"]["recommended"]
    late = run_engines(with_capacity(mixed_input(chained(6)), start_date=date(2027, 1, 4), target_date=finish)).outputs
    assert late["client"]["target"]["verdict"] != "met" and late["client"]["recommended"] is None
    assert all(not r["meets_target"] for r in priced(late))


def test_role_short_row_unselectable():
    base = mixed_input()
    ok = run_engines(base)
    out = run_engines(with_capacity(base, role_availability={"devops": D(2)}))
    shares = ok.outputs["estimate"]["role_hours"]
    assert D(shares["devops"]) > 0
    short = [(c, i) for c, i in zip(out.outputs["client"]["menu"], out.outputs["internal"]["rows"]) if c["priced"]]
    assert short
    assert any(i["role_capacity_short"] == ["devops"] for _, i in short)  # not vacuous
    for client, internal in short:
        demand = client["resources"] * D(client["pace"]) * D(shares["devops"]) / sum(D(v) for v in shares.values())
        assert (internal["role_capacity_short"] == ["devops"]) == (demand > 2)
        if demand > 2:
            assert client["selectable"] is False and client["advice"] == "Needs owner review before signature"


def test_role_availability_ok_row_unchanged():
    base = mixed_input()
    plain = run_engines(base).outputs
    roomy = run_engines(with_capacity(base, role_availability={"devops": D(1000), "senior": D(1000)})).outputs
    assert roomy["client"] == plain["client"]
    assert all(r["role_capacity_short"] == [] for r in roomy["internal"]["rows"])


def test_phase3_role_availability_floor_extends_dates_and_target_without_changing_effort_or_price():
    from app.services.engine_runs.calendar import end_date
    from app.services.engine_runs.schemas import QuotePolicy

    base = with_capacity(mixed_input(), resources_min=1, resources_max=1)
    plain = run_engines(base.model_copy(update={"quote_policy": QuotePolicy(percentile=80)}))
    constrained_input = with_capacity(base, role_availability={"devops": D(1)}).model_copy(
        update={"quote_policy": QuotePolicy(percentile=80)})
    constrained = run_engines(constrained_input)
    assert constrained.status == "complete", constrained.reason
    before, row = priced(plain.outputs)[0], priced(constrained.outputs)[0]
    role_hours = {role: D(hours) for role, hours in constrained.outputs["estimate"]["role_hours"].items()}
    total_role_hours = sum(role_hours.values())
    floor = D(row["billed_hours"]) * role_hours["devops"] / total_role_hours
    assert floor > D(before["elapsed_weeks"])
    assert D(row["elapsed_weeks"]) == floor.quantize(D("0.01"))
    assert row["end_date"] == end_date(constrained_input.capacity.start_date, D(row["elapsed_weeks"])).isoformat()
    assert row["billed_hours"] == before["billed_hours"] and row["fee"] == before["fee"]
    assert constrained.outputs["estimate"]["hours"] == plain.outputs["estimate"]["hours"]
    internal = next(item for item in constrained.outputs["internal"]["rows"] if item["row_id"] == row["row_id"])
    assert internal["role_capacity_short"] == ["devops"] and not row["selectable"]
    assert constrained.outputs["client"]["recommended"] is None

    targeted_input = with_capacity(
        constrained_input, target_date=date.fromisoformat(row["end_date"]) - timedelta(days=1),
    )
    targeted = run_engines(targeted_input)
    targeted_row = priced(targeted.outputs)[0]
    assert targeted_row["end_date"] == row["end_date"] and not targeted_row["meets_target"]
    assert targeted.outputs["client"]["target"] == {
        "date": targeted_input.capacity.target_date.isoformat(),
        "verdict": "not_achievable",
        "chain_end": targeted_row["end_date"],
    }


def test_phase2_role_availability_output_bytes_are_unchanged():
    import hashlib

    from app.estimation.canonical import canonical_json

    result = run_engines(with_capacity(mixed_input(), role_availability={"devops": D(2)}))
    assert result.status == "complete", result.reason
    assert hashlib.sha256(canonical_json(result.outputs).encode()).hexdigest() == (
        "89423dee8174e505c0574b34c1e4fbe08e8f63b0b082275c374dbfc26b622bdc"
    )


def test_legacy_rows_unchanged():
    from tests.engine_run_fixtures import synthetic_input
    out = run_engines(synthetic_input()).outputs
    assert "schedule" not in out
    assert all("elapsed_weeks" not in r and "waits_extend" not in r for r in out["client"]["menu"])
    assert all("role_capacity_short" not in r for r in out["internal"]["rows"])


def test_dependency_cycle_through_a_package_needs_review():
    packages = [sfp_package(), delivery_package(depends_on=["WP-003"]), security_package(depends_on=["WP-002"])]
    result = run_engines(mixed_input(packages))
    assert result.status == "needs_review" and "cycle" in result.reason


def test_waited_row_documents_state_elapsed_weeks_and_its_end_date():
    from app.services import engine_pricing_render as render
    from app.services.charts import data as chart_data
    from app.services.engine_runs.calendar import end_date
    from tests.engine_run_fixtures import view_from

    inputs = mixed_input(chained(3))
    out = run_engines(inputs).outputs
    row = next(r for r in priced(out) if r["waits_extend"] and r["selectable"])
    elapsed = D(row["elapsed_weeks"])
    assert elapsed > D(row["weeks"])
    assert row["end_date"] == end_date(inputs.capacity.start_date, elapsed, frozenset(inputs.capacity.holidays)).isoformat()
    view = view_from(inputs, row["row_id"])
    facts = render.facts_block(view, "")
    assert f"for {row['elapsed_weeks']} weeks; estimated completion {render.day(row['end_date'])}" in facts
    assert f"for {row['weeks']} weeks" not in facts
    days = [d["end_date"] for d in view.milestone_dates]
    assert days == sorted(days) and days[-1] == row["end_date"]
    assert chart_data._rate(row, D(100)) == D(100) / elapsed
