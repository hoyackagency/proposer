"""Target-date facts (WS6 spec A3)."""

from datetime import date
from decimal import Decimal

from app.services.engine_runs.calendar import working_weeks
from app.services.engine_runs.pipeline import run_engines
from tests.engine_run_fixtures import synthetic_input

HOLIDAYS = frozenset({date(2026, 11, 26), date(2026, 11, 27)})


def test_working_weeks_count_monday_to_friday_minus_holidays() -> None:
    assert working_weeks(date(2026, 11, 2), date(2026, 11, 6)) == Decimal(1)
    assert working_weeks(date(2026, 11, 7), date(2026, 11, 8)) == Decimal(0)
    assert working_weeks(date(2026, 11, 23), date(2026, 11, 27), HOLIDAYS) == Decimal("0.6")
    assert working_weeks(date(2026, 11, 6), date(2026, 11, 2)) == Decimal(0)


def client_for(**capacity) -> dict:
    result = run_engines(synthetic_input(**capacity))
    assert result.status == "complete", result.reason
    return result.outputs["client"]


def rows(client) -> dict:
    return {row["row_id"]: row for row in client["menu"]}


def test_a_target_some_team_meets_is_met() -> None:
    client = client_for(target_date=date(2027, 12, 31))
    assert client["target"] == {"date": "2027-12-31", "verdict": "met", "chain_end": "2027-05-17"}
    assert rows(client)["R1@30"]["done_by_target_pct"] == 100


def test_a_target_before_the_chain_ends_is_not_achievable() -> None:
    client = client_for(target_date=date(2027, 3, 1))
    assert client["target"]["verdict"] == "not_achievable" and client["target"]["chain_end"] == "2027-05-17"
    assert (rows(client)["R1@30"]["done_by_target_pct"], rows(client)["R2@30"]["done_by_target_pct"]) == (35, 61)


def test_no_offered_team_meeting_a_reachable_target_is_not_met_offered() -> None:
    client = client_for(resources_max=1, target_date=date(2027, 6, 30))
    assert client["target"]["verdict"] == "not_met_offered"
    assert rows(client)["R1@30"]["done_by_target_pct"] == 71


def test_a_larger_team_meeting_the_target_is_still_met() -> None:
    client = client_for(target_date=date(2027, 6, 30))
    assert client["target"]["verdict"] == "met"
    assert (rows(client)["R1@30"]["meets_target"], rows(client)["R2@30"]["meets_target"]) == (False, True)
    assert (rows(client)["R1@30"]["done_by_target_pct"], rows(client)["R2@30"]["done_by_target_pct"]) == (71, 100)


def test_a_row_that_misses_the_target_shows_at_most_99_percent() -> None:
    client = client_for(target_date=date(2027, 5, 15))
    assert rows(client)["R2@30"]["meets_target"] is False
    assert rows(client)["R2@30"]["done_by_target_pct"] == 99


def test_a_target_on_or_before_the_start_is_zero_done_and_not_achievable() -> None:
    client = client_for(target_date=date(2026, 10, 1))
    assert client["target"]["verdict"] == "not_achievable"
    assert {row["done_by_target_pct"] for row in client["menu"] if row["priced"]} == {0}


def test_no_target_date_means_no_target_facts() -> None:
    client = client_for()
    assert "target" not in client
    assert not any("done_by_target_pct" in row for row in client["menu"])
