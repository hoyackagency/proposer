# backend/tests/test_engine_run_schemas.py
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.services.engine_runs.schemas import AdoptRun, CapacitySettings, EngineRunInput
from tests.engine_run_fixtures import lmi_available, lmi_input, synthetic_input


def test_synthetic_input_is_valid_and_round_trips() -> None:
    data = synthetic_input()
    again = EngineRunInput.model_validate_json(data.model_dump_json())
    assert again == data
    assert len(again.runs) == 3 and len(again.classifications) == 3 and again.adopt == "majority"


def test_exactly_three_runs_and_classification_lists() -> None:
    raw = synthetic_input().model_dump(mode="json")
    with pytest.raises(ValidationError):
        EngineRunInput.model_validate({**raw, "runs": raw["runs"][:2]})
    with pytest.raises(ValidationError):
        EngineRunInput.model_validate({**raw, "classifications": raw["classifications"][:2]})


def test_adopt_override_needs_a_reason_and_a_valid_run() -> None:
    with pytest.raises(ValidationError):
        AdoptRun(run=2, reason="   ")
    with pytest.raises(ValidationError):
        AdoptRun(run=4, reason="x")
    assert AdoptRun(run=3, reason="majority list unusable").run == 3


def test_requirement_ids_must_be_unique() -> None:
    raw = synthetic_input().model_dump(mode="json")
    with pytest.raises(ValidationError):
        EngineRunInput.model_validate({**raw, "requirements": raw["requirements"] + raw["requirements"][:1]})


def test_capacity_bounds() -> None:
    with pytest.raises(ValidationError):
        CapacitySettings(start_date=date(2026, 11, 2), resources_min=4, resources_max=2)
    with pytest.raises(ValidationError):
        CapacitySettings(start_date=date(2026, 11, 2), paces=[Decimal("0")])
    with pytest.raises(ValidationError):
        CapacitySettings(start_date=date(2026, 11, 2), resources_max=11)


@pytest.mark.skipif(not lmi_available(), reason="LMI v1 mechanics are not on this machine (docs/ is gitignored)")
def test_lmi_fixture_loads() -> None:
    data = lmi_input()
    assert len(data.requirements) == 47 and data.adopt.run == 3 and data.maturity.state == "apd"
