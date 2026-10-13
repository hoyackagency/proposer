# backend/tests/test_engine_run_schedule.py
from datetime import date
from decimal import Decimal

import pytest

from app.services.engine_runs.calendar import end_date
from app.services.engine_runs.critical_path import DependencyError, longest_chain
from app.services.engine_runs.pipeline import run_engines
from tests.engine_run_fixtures import synthetic_input

H = {"R-001": Decimal("10"), "R-002": Decimal("30"), "R-003": Decimal("5"), "R-004": Decimal("50")}


def test_longest_chain_follows_dependencies() -> None:
    hours, chain = longest_chain(H, {"R-002": ["R-001"], "R-003": ["R-002"]}, set(H))
    assert chain in (["R-001", "R-002", "R-003"], ["R-004"])
    assert hours == Decimal("50") and chain == ["R-004"]  # 45 < 50: the standalone requirement wins
    hours, chain = longest_chain(H, {"R-002": ["R-001"], "R-004": ["R-002"]}, set(H))
    assert hours == Decimal("90") and chain == ["R-001", "R-002", "R-004"]


def test_cycles_raise() -> None:
    with pytest.raises(DependencyError, match="cycle"):
        longest_chain(H, {"R-001": ["R-002"], "R-002": ["R-001"]}, set(H))


def test_skipped_requirements_are_ignored_but_unknown_ids_raise() -> None:
    known = set(H) | {"R-009"}  # R-009 exists but is withdrawn or struck: it has no hours
    hours, chain = longest_chain(H, {"R-002": ["R-009", "R-001"]}, known)
    assert chain[-2:] == ["R-001", "R-002"] or chain == ["R-004"]
    with pytest.raises(DependencyError, match="R-404"):
        longest_chain(H, {"R-002": ["R-404"]}, known)


def test_end_date_counts_working_days_from_the_start() -> None:
    assert end_date(date(2026, 11, 2), Decimal("1")) == date(2026, 11, 6)        # Mon + 5 working days -> Fri
    assert end_date(date(2026, 11, 2), Decimal("1.2")) == date(2026, 11, 9)      # 6 working days -> next Mon
    assert end_date(date(2026, 11, 2), Decimal("0.1")) == date(2026, 11, 2)      # part of a day rounds up to one day


def test_end_date_skips_weekends_and_holidays_from_a_weekend_start() -> None:
    holidays = frozenset({date(2026, 11, 26), date(2026, 11, 27)})
    assert end_date(date(2026, 10, 31), Decimal("1"), holidays) == date(2026, 11, 6)       # Saturday start: first day is Mon
    assert end_date(date(2026, 11, 23), Decimal("1"), holidays) == date(2026, 12, 1)       # Thu/Fri holidays skipped


def test_pipeline_records_the_critical_path() -> None:
    result = run_engines(synthetic_input())
    assert result.status == "complete", result.reason
    block = result.outputs["critical_path"]
    assert Decimal(block["hours"]) > 0 and block["r_ids"][-1] in {"R-005", "R-003", "R-004"}


def test_unknown_dependency_is_needs_review() -> None:
    data = synthetic_input()
    bad = [r.model_copy(update={"depends_on": ["R-999"]}) if r.requirement.r_id == "R-004" else r for r in data.requirements]
    result = run_engines(data.model_copy(update={"requirements": bad}))
    assert result.status == "needs_review" and "R-999" in result.reason
