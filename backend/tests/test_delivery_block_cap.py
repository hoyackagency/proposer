from decimal import Decimal

import pytest

import app.services.document_service as docs
from app.services.engine_runs import service
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import EngineRunInput
from app.services.export_check.model import ExportBlocked
from tests.engine_run_fixtures import synthetic_input
from tests.fixtures.estimation.pilots import tiny_integration
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_mixed_estimate import functional_bottom_up
from tests.test_mixed_pipeline import mixed_input
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401
from tests.test_story_point_engine import story_input


def test_non_story_cap_is_allowed_but_story_blocks_remain_story_only() -> None:
    inputs = mixed_input().model_copy(update={"delivery_block_cap_hours": Decimal(850)})
    assert EngineRunInput.model_validate_json(inputs.model_dump_json()).delivery_block_cap_hours == Decimal(850)
    data = inputs.model_dump(mode="json")
    data["delivery_blocks"] = [story_input().delivery_blocks[0].model_dump(mode="json")]
    with pytest.raises(ValueError, match="delivery_blocks require bidding_methodology=story_points"):
        EngineRunInput.model_validate(data)


def test_legacy_sfp_cap_controls_grouping_and_rejects_requirement_and_owner_milestone() -> None:
    capped = run_engines(synthetic_input().model_copy(update={"delivery_block_cap_hours": 400}))
    assert capped.status == "complete", capped.reason
    hours = capped.outputs["estimate"]["requirement_hours"]["P50"]
    assert [milestone["r_ids"] for milestone in capped.outputs["estimate"]["milestones"]] == [
        ["R-001"], ["R-002"], ["R-003"], ["R-004"], ["R-005"],
    ]
    for milestone in capped.outputs["estimate"]["milestones"]:
        assert sum((Decimal(hours[r_id]) for r_id in milestone["r_ids"]), Decimal(0)) <= 400

    oversized = run_engines(synthetic_input().model_copy(update={"delivery_block_cap_hours": 250}))
    assert oversized.status == "needs_review"
    assert "requirements exceed the 250-hour" in oversized.reason
    assert "R-002" in oversized.reason

    one_milestone = synthetic_input(
        milestone_plan=[{"lines": [{"r_ids": "rest", "activities": "all"}]}],
    ).model_copy(update={"delivery_block_cap_hours": 400})
    refused = run_engines(one_milestone)
    assert refused.status == "needs_review"
    assert "M1 has" in refused.reason and "400-hour delivery-block cap" in refused.reason


def test_mixed_sfp_cap_rejects_requirement_package_and_single_unit() -> None:
    requirement = run_engines(mixed_input().model_copy(update={"delivery_block_cap_hours": 300}))
    assert requirement.status == "needs_review"
    assert "requirements exceed the 300-hour" in requirement.reason and "R-001" in requirement.reason

    package = run_engines(mixed_input().model_copy(update={"delivery_block_cap_hours": 800}))
    assert package.status == "needs_review"
    assert "WP-001 has" in package.reason and "800-hour delivery-block cap" in package.reason

    bottom_up = functional_bottom_up()
    lines = list(bottom_up.lines)
    lines[0] = lines[0].model_copy(update={"quantity": Decimal(20)})
    data = tiny_integration().model_dump(mode="json")
    data["packages"] = [bottom_up.model_copy(update={"lines": lines}).model_dump(mode="json")]
    data["delivery_block_cap_hours"] = "100"
    unit = run_engines(EngineRunInput.model_validate(data))
    assert unit.status == "needs_review" and "100-hour delivery-block cap" in unit.reason


def test_capped_sfp_run_is_service_stamped_and_export_uses_non_story_milestones(offered) -> None:  # noqa: F811
    session, proposal, _, tmp_path = offered
    proposal.max_block_hours = 850
    session.add(proposal)
    session.commit()

    run = service.create_run(session, proposal.id, mixed_input())

    assert run.status == "complete", run.reason
    assert run.inputs["delivery_block_cap_hours"] == "850"
    base = run.outputs["estimate"]["requirement_hours"]["P50"]
    for milestone in run.outputs["estimate"]["milestones"]:
        assert sum((Decimal(base[r_id]) for r_id in milestone["r_ids"]), Decimal(0)) <= 850
    service.adopt(session, proposal.id, run.id)
    row = next(row for row in run.outputs["client"]["menu"] if row["priced"])
    service.set_offer(session, proposal.id, run.id, row["row_id"])
    proposal.max_block_hours = 700
    proposal.include_charts = False
    session.add(proposal)
    session.commit()

    with pytest.raises(ExportBlocked) as caught:
        docs.generate_markdown(session, proposal.id, output_dir=tmp_path / "capped-sfp")

    findings = [finding for finding in caught.value.report.blocking if finding.id == "delivery_block_too_large"]
    assert [finding.excerpt for finding in findings] == ["M1"]
    assert "700-hour" in findings[0].message


def _delivery_block_findings(session, proposal, tmp_path) -> list:
    """The delivery_block_too_large findings of an unforced Markdown export (empty when it exports)."""
    try:
        docs.generate_markdown(session, proposal.id, output_dir=tmp_path)
    except ExportBlocked as caught:
        return [finding for finding in caught.report.blocking if finding.id == "delivery_block_too_large"]
    return []


@pytest.mark.parametrize(("label", "make_input", "cap"), [("legacy-sfp", synthetic_input, 300), ("mixed", mixed_input, 850)])
def test_non_story_export_compares_the_cap_on_base_hours_not_priced_hours(offered, label, make_input, cap) -> None:  # noqa: F811
    """The engine accepts blocks under the cap in base hours; their priced (P70) hours may exceed it, and the export
    must not block a run that re-running the engine cannot change."""
    session, proposal, _, tmp_path = offered
    proposal.max_block_hours = cap
    proposal.include_charts = False
    session.add(proposal)
    session.commit()

    run = service.create_run(session, proposal.id, make_input())
    assert run.status == "complete", run.reason
    base = run.outputs["estimate"]["requirement_hours"]["P50"]
    client = run.outputs["client"]["milestones"]
    assert all(sum((Decimal(base[r_id]) for r_id in m["r_ids"]), Decimal(0)) <= cap for m in client)
    assert any(Decimal(m["hours"]) > cap for m in client), "fixture must price a block above the cap"
    assert all("base_hours" not in m for m in client)
    service.adopt(session, proposal.id, run.id)
    row = next(row for row in run.outputs["client"]["menu"] if row["priced"])
    service.set_offer(session, proposal.id, run.id, row["row_id"])

    assert _delivery_block_findings(session, proposal, tmp_path / label) == []

    proposal.max_block_hours = cap - 100  # the owner lowers the cap after the run: still caught, on base hours
    session.add(proposal)
    session.commit()
    findings = _delivery_block_findings(session, proposal, tmp_path / f"{label}-lowered")
    assert findings and all(f"{cap - 100}-hour" in finding.message for finding in findings)


def test_capped_milestone_plan_records_internal_base_hours_and_uncapped_runs_do_not() -> None:
    planned = run_engines(synthetic_input(
        milestone_plan=[{"lines": [{"r_ids": "rest", "activities": "all"}]}],
    ).model_copy(update={"delivery_block_cap_hours": 1200}))
    assert planned.status == "complete", planned.reason
    [internal] = planned.outputs["estimate"]["milestones"]
    [client] = planned.outputs["client"]["milestones"]
    assert Decimal(internal["base_hours"]) <= 1200 < Decimal(client["hours"])
    assert Decimal(internal["base_hours"]) == Decimal(planned.outputs["estimate"]["base_hours"])
    assert "base_hours" not in client

    uncapped = run_engines(synthetic_input())
    assert all("base_hours" not in m for m in uncapped.outputs["estimate"]["milestones"])


def test_a_run_stored_before_base_hours_keeps_the_priced_hours_basis() -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services.export_check.facts import _milestone_blocks

    milestones = [{"id": "M1", "r_ids": ["R-001"], "hours": "120.0"}]
    view = SimpleNamespace(run_id=str(uuid4()), milestones=milestones)
    legacy = SimpleNamespace(get=lambda *_: SimpleNamespace(outputs={"estimate": {"milestones": [{"id": "M1", "r_ids": ["R-001"]}]}}))
    assert _milestone_blocks(legacy, view) == milestones
    stamped = SimpleNamespace(get=lambda *_: SimpleNamespace(
        outputs={"estimate": {"milestones": [{"id": "M1", "r_ids": ["R-001"], "base_hours": "95.5"}]}}))
    assert _milestone_blocks(stamped, view) == [{"id": "M1", "hours": "95.5"}]
