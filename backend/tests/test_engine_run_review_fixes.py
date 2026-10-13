"""Regressions from the WS3a final review."""
from decimal import ROUND_HALF_UP, Decimal

from app.estimation.engine.schemas import ItemClassification
from app.models import Client, Proposal
from app.services.engine_runs.pipeline import run_engines
from tests.engine_run_fixtures import synthetic_input

CLIENT_UNSAFE = ("isbsg", "utiliz", "margin", "floor", "gross", "engine unit")


def strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, str):
        yield value


def test_majority_item_takes_the_classification_of_its_own_source_run() -> None:
    data = synthetic_input()
    baseline = run_engines(data).outputs["estimate"]["hours"]["P70"]
    run1 = data.runs[0]
    odd = [e.model_copy(update={"reads": ["LF-R-002-1"]}) if e.ep_id == "EP-R-002-6" else e for e in run1.elementary_processes]
    run1 = run1.model_copy(update={"elementary_processes": odd})
    classes1 = [c.model_copy(update={"complexity": "very_high"}) if c.item_id == "EP-R-002-6" else c for c in data.classifications[0]]
    result = run_engines(data.model_copy(update={"runs": [run1, data.runs[1], data.runs[2]],
                                                 "classifications": [classes1, data.classifications[1], data.classifications[2]]}))
    assert result.status == "complete", result.reason
    assert {"run": 1, "item_id": "EP-R-002-6"} in result.outputs["gate"]["minority"]
    assert result.outputs["estimate"]["hours"]["P70"] == baseline


def test_client_rows_reconcile_unit_hours_and_fee() -> None:
    result = run_engines(synthetic_input())
    milestones = len(result.outputs["estimate"]["milestones"])
    row = next(r for r in result.outputs["client"]["menu"] if r["row_id"] == "R1@30")
    assert {"billed_hours", "premium_unit"} <= set(row)
    implied = (Decimal(row["unit"]) * Decimal(row["billed_hours"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    assert abs(Decimal(row["fee"]) - implied) <= Decimal("0.01") * milestones


def test_client_view_strings_carry_no_internal_wording() -> None:
    result = run_engines(synthetic_input(resources_max=6))
    assert any(not r["selectable"] for r in result.outputs["client"]["menu"])  # R5/R6 need owner review
    leaked = [s for s in strings(result.outputs["client"]) if any(word in s.lower() for word in CLIENT_UNSAFE)]
    assert leaked == []
    raw = [r.get("advice") for r in result.outputs["internal"]["rows"] if r.get("advice")]
    assert any("ISBSG" in a for a in raw)  # the engine's wording is kept internally


def test_offer_changes_do_not_change_the_review_binding() -> None:
    from app.services.adversarial.packet import proposal_binding

    client_id = Client().id
    first = Proposal(client_id=client_id, title="t")
    second = first.model_copy(update={"engine_offer_json": '{"run_id": "x", "row_id": "R1@30"}'})
    assert proposal_binding(first) == proposal_binding(second)
    assert proposal_binding(first) != proposal_binding(first.model_copy(update={"upwork_safe": True}))
