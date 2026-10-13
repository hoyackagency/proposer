# backend/tests/test_engine_run_pipeline_estimate.py
from decimal import Decimal

import pytest

from app.estimation.engine.schemas import ItemClassification
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import AdoptRun
from tests.engine_run_fixtures import lmi_available, lmi_input, synthetic_input


def _without(run, r_id):
    """A valid run that drops every item of one requirement: it passes validation and fails the gate."""
    return run.model_copy(update={
        "elementary_processes": [e for e in run.elementary_processes if e.primary_r_id != r_id],
        "logical_files": [lf for lf in run.logical_files if lf.primary_r_id != r_id],
    })


def test_synthetic_run_passes_the_gate_and_estimates() -> None:
    result = run_engines(synthetic_input())
    assert result.status == "complete", result.reason
    out = result.outputs
    assert out["gate"]["passed"] is True and out["gate"]["adopted"] == "majority"
    assert out["classify"]["missing"] == []
    hours = {p: Decimal(out["estimate"]["hours"][p]) for p in ("P50", "P70", "P80")}
    assert hours["P50"] < hours["P70"] < hours["P80"]
    assert out["estimate"]["milestones"] and all(m["r_ids"] for m in out["estimate"]["milestones"])


def test_gate_failure_without_override_is_gate_failed() -> None:
    data = synthetic_input()
    small = _without(data.runs[0], "R-005")
    failing = data.model_copy(update={"runs": [data.runs[0], small, data.runs[0]]})
    result = run_engines(failing)
    assert result.status == "gate_failed" and "ARE" in result.reason
    assert "estimate" not in result.outputs


def test_adopt_override_runs_despite_a_failed_gate() -> None:
    data = synthetic_input()
    small = _without(data.runs[0], "R-005")
    overridden = data.model_copy(update={"runs": [data.runs[0], small, data.runs[0]], "adopt": AdoptRun(run=1, reason="owner choice")})
    result = run_engines(overridden)
    assert result.status == "complete", result.reason
    assert result.outputs["gate"]["passed"] is False
    assert result.outputs["gate"]["adopted"] == "run 1" and result.outputs["gate"]["override_reason"] == "owner choice"


def test_missing_classification_is_needs_review_naming_items() -> None:
    data = synthetic_input()
    trimmed = [c for c in data.classifications[0] if c.item_id != "EP-R-001-1"]
    result = run_engines(data.model_copy(update={"classifications": [trimmed, trimmed, trimmed]}))
    assert result.status == "needs_review" and "EP-R-001-1" in result.reason
    assert result.outputs["classify"]["missing"] == ["EP-R-001-1"]


def test_majority_items_with_run_qualified_ids_find_their_classification() -> None:
    from app.services.engine_runs.pipeline import classification_for

    data = synthetic_input()
    item = data.runs[0].elementary_processes[0]
    renamed = item.model_copy(update={"ep_id": f"{item.ep_id}-run1"})
    found = classification_for(renamed, data.runs, data.classifications)
    assert isinstance(found, ItemClassification) and found.item_id == renamed.ep_id


@pytest.mark.skipif(not lmi_available(), reason="LMI v1 mechanics are not on this machine (docs/ is gitignored)")
def test_lmi_v1_hours_are_reproduced() -> None:
    result = run_engines(lmi_input())
    assert result.status == "complete", result.reason
    hours = result.outputs["estimate"]["hours"]
    assert (hours["P50"], hours["P70"], hours["P80"]) == ("2762.5", "3668.5", "4355.1")
