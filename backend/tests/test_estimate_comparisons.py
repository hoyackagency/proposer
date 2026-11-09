"""Immutable sensitivity comparisons, materialized scenario runs and unit-specific deltas (Phase 3)."""

import json
from dataclasses import replace
from decimal import Decimal as D
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlmodel import select

from app.estimation.canonical import sha256_of
from app.estimation.methods.packages import Basis
from app.estimation.risk.schemas import RiskAllocation, RiskEvent
from app.models import Proposal
from app.models.engine_run import EngineRun
from app.models.estimate_comparison import EstimateComparison
from app.models.estimation_evidence import EstimateAuditEvent, ImmutablePayloadError
from app.schemas.company_profile import CompanyProfile
from app.services.company_profile import save_profile
from app.services.engine_pricing import ConflictError
from app.services.engine_runs import service
from app.services.engine_runs.schemas import EngineRunInput, QuotePolicy
from app.services.estimation_evidence import artifacts, comparisons
from app.services.estimation_evidence.comparisons import ComparisonInput
from app.services.estimation_evidence.replay import replay_run
from tests.test_engine_run_routes import api  # noqa: F401
from tests.test_mixed_ai import ai_input, application, target
from tests.test_mixed_estimate import delivery_package, security_package, sfp_package
from tests.test_mixed_pipeline import db, mixed_input  # noqa: F401
from tests.test_mixed_risk import risk_model


def _base(session, proposal, inputs=None):
    run = service.create_run(session, proposal.id, inputs or mixed_input())
    assert run.status == "complete", run.reason
    row = next(row["row_id"] for row in run.outputs["client"]["menu"] if row["priced"])
    return run, row


def _create(session, proposal, base, row_id, driver):
    return comparisons.create_comparison(
        session, proposal.id, ComparisonInput(base_run_id=base.id, row_id=row_id, driver=driver), channel="mcp",
    )


def _risk_with_event():
    event = RiskEvent(
        risk_id="RSK-001",
        title="Integration uncertainty",
        driver="External interface changes",
        owner="Delivery lead",
        probability=D("0.2"),
        low_hours=D("4"),
        mode_hours=D("8"),
        high_hours=D("12"),
        treatment="Confirm the interface before build",
        allocations=[
            RiskAllocation(package_id="WP-001", share=D("0.5")),
            RiskAllocation(package_id="WP-002", share=D("0.25")),
            RiskAllocation(package_id="WP-003", share=D("0.25")),
        ],
        impact_basis=Basis(status="judgment", note="Synthetic comparison risk"),
        overlap="separate",
    )
    return risk_model(100).model_copy(update={"events": [event]})


def _delta(comparison):
    return json.loads(comparison.delta_json)


def _assert_scenario_trace(session, scenario):
    from app.estimation.trace import reconcile
    from app.models.estimation_evidence import EngineRunTrace

    nodes = json.loads(session.get(EngineRunTrace, scenario.id).nodes_json)
    assert nodes and all(node["use_status"] == "scenario_only" for node in nodes)
    total = next(node for node in nodes
                 if node["node_id"] == f"effort.total.P{scenario.outputs['estimate']['quote_percentile']}")
    assert total["use_status"] == scenario.outputs["estimate"]["use_status"] == "scenario_only"
    assert reconcile(nodes, scenario.outputs) == []


def test_no_ai_preserves_base_and_offer_and_scenario_is_immutable_and_non_offerable(db):  # noqa: F811
    session, proposal = db
    save_profile(session, CompanyProfile(labor_cost_rates={
        "senior": 80, "engineer_qa": 50, "project_management": 60, "devops": 70,
    }))
    base, row_id = _base(session, proposal)
    service.adopt(session, proposal.id, base.id)
    offer = service.set_offer(session, proposal.id, base.id, row_id)
    before = (base.inputs_json, base.outputs_json, base.versions_json, base.inputs_sha256, base.outputs_sha256,
              base.artifacts_sha256, base.adopted)
    save_profile(session, CompanyProfile(labor_cost_rates={
        "senior": 1, "engineer_qa": 1, "project_management": 1, "devops": 1,
    }))

    comparison = _create(session, proposal, base, row_id, {"kind": "no_ai"})
    session.expire_all()
    base = session.get(EngineRun, base.id)
    scenario = session.get(EngineRun, comparison.scenario_run_id)
    assert (base.inputs_json, base.outputs_json, base.versions_json, base.inputs_sha256, base.outputs_sha256,
            base.artifacts_sha256, base.adopted) == before
    assert proposal.engine_offer == offer
    assert scenario.inputs["commercial"] == base.inputs["commercial"]
    assert scenario.inputs["labor_cost"] == base.inputs["labor_cost"]
    assert scenario.inputs["ai"] == {"applications": []}
    assert scenario.inputs["scenario"] == {
        "base_run_id": str(base.id), "comparison_id": str(comparison.id), "driver": "no_ai", "parameters": {},
    }
    assert scenario.outputs["scenario"]["use_status"] == "scenario_only"
    assert service.summary(base)["scenario_only"] is False
    assert service.summary(scenario)["scenario_only"] is True
    assert scenario.outputs["client"]["use_status"] == "scenario_only"
    assert all(not row["selectable"] for row in scenario.outputs["client"]["menu"] if row["priced"])
    assert comparison.driver_sha256 == sha256_of(json.loads(comparison.driver_json))
    assert comparison.delta_sha256 == sha256_of(_delta(comparison))
    assert comparison.base_run_sha256 == comparisons.run_payload_hash(base)
    assert comparison.scenario_run_sha256 == comparisons.run_payload_hash(scenario)
    event = session.exec(select(EstimateAuditEvent).where(EstimateAuditEvent.entity == "comparison")).one()
    assert event.action == "create" and event.channel == "mcp"
    assert json.loads(event.detail_json)["scenario_run_id"] == str(scenario.id)

    with pytest.raises(ValueError, match="cannot be adopted or offered"):
        service.adopt(session, proposal.id, scenario.id)
    with pytest.raises(ConflictError, match="cannot be adopted or offered"):
        service.set_offer(session, proposal.id, scenario.id, row_id, exception_reason="owner exception cannot waive this")
    session.refresh(proposal)
    assert proposal.engine_offer == offer
    assert replay_run(session, proposal.id, scenario.id).status == "reproduced"
    _assert_scenario_trace(session, scenario)


def test_api_crud_and_public_create_run_rejects_scenario_metadata(api):  # noqa: F811
    http, proposal = api
    root = f"/api/v1/proposals/{proposal.id}"
    created = http.post(f"{root}/engine-runs", json=json.loads(mixed_input().model_dump_json()))
    assert created.status_code == 201, created.text
    base = created.json()
    row_id = next(row["row_id"] for row in base["outputs"]["client"]["menu"] if row["priced"])
    response = http.post(f"{root}/estimate-comparisons", json={
        "base_run_id": base["id"], "row_id": row_id, "driver": {"kind": "sfp_size_multiplier", "multiplier": "1.1"},
    }, headers={"X-Proposer-Channel": "mcp"})
    assert response.status_code == 201, response.text
    comparison = response.json()
    assert comparison["channel"] == "mcp" and comparison["delta"]["quote_percentile"] == 70
    listed = http.get(f"{root}/engine-runs").json()
    assert {row["id"]: row["scenario_only"] for row in listed} == {base["id"]: False, comparison["scenario_run_id"]: True}
    assert http.get(f"{root}/estimate-comparisons").json() == [comparison]
    assert http.get(f"{root}/estimate-comparisons/{comparison['id']}").json() == comparison
    assert http.get(f"{root}/estimate-comparisons/{uuid4()}").status_code == 404
    invalid = http.post(f"{root}/estimate-comparisons", json={
        "base_run_id": base["id"], "row_id": row_id, "driver": {"kind": "pdr_multiplier", "multiplier": "0"},
    })
    assert invalid.status_code == 409 and "greater than zero" in invalid.json()["detail"]

    forged = json.loads(mixed_input().model_dump_json())
    forged["scenario"] = {"base_run_id": base["id"], "comparison_id": str(uuid4()), "driver": "no_ai", "parameters": {}}
    rejected = http.post(f"{root}/engine-runs", json=forged)
    assert rejected.status_code == 409 and "service-stamped" in rejected.json()["detail"]


def test_pdr_scenario_cannot_be_chained_into_a_role_comparison(db):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal)
    first = _create(session, proposal, base, row_id, {"kind": "pdr_multiplier", "multiplier": "1.2"})
    scenario = session.get(EngineRun, first.scenario_run_id)
    before = scenario.inputs_json
    with pytest.raises(ConflictError, match="cannot be used as a base run"):
        _create(session, proposal, scenario, row_id, {
            "kind": "role_availability", "role": "devops", "hours_per_week": "1",
        })
    assert scenario.inputs_json == before
    assert session.exec(select(EstimateComparison).where(EstimateComparison.proposal_id == proposal.id)).all() == [first]


def test_wrong_proposal_incomplete_and_altered_bases_are_refused(db):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal)
    other = Proposal(client_id=proposal.client_id, title="Other")
    session.add(other)
    session.commit()
    data = ComparisonInput(base_run_id=base.id, row_id=row_id, driver={"kind": "no_ai"})
    with pytest.raises(LookupError, match="Engine run not found"):
        comparisons.create_comparison(session, other.id, data)
    with pytest.raises(LookupError, match="Estimate comparison not found"):
        comparison = _create(session, proposal, base, row_id, {"kind": "no_ai"})
        comparisons.get_comparison(session, other.id, comparison.id)

    incomplete_input = mixed_input().model_dump(mode="python")
    incomplete_input["classifications"] = [
        [item for item in run if item["item_id"] != "EP-R-001-1"] for run in incomplete_input["classifications"]
    ]
    incomplete = service.create_run(session, proposal.id, EngineRunInput.model_validate(incomplete_input))
    assert incomplete.status == "needs_review"
    with pytest.raises(ConflictError, match="only a complete run"):
        _create(session, proposal, incomplete, row_id, {"kind": "no_ai"})

    session.connection().execute(text("UPDATE engine_run SET outputs_sha256 = 'altered' WHERE id = :id"), {"id": base.id.hex})
    session.expire_all()
    with pytest.raises(ConflictError, match="intact"):
        _create(session, proposal, base, row_id, {"kind": "no_ai"})


def test_sfp_scope_and_pdr_multipliers_change_effort_cost_price_and_replay(db):  # noqa: F811
    session, proposal = db
    save_profile(session, CompanyProfile(labor_cost_rates={
        "senior": 80, "engineer_qa": 50, "project_management": 60, "devops": 70,
    }))
    for kind in ("sfp_size_multiplier", "pdr_multiplier"):
        base, row_id = _base(session, proposal)
        comparison = _create(session, proposal, base, row_id, {"kind": kind, "multiplier": "1.1"})
        delta = _delta(comparison)
        assert D(delta["effort"]["delta"]) > 0
        assert D(delta["schedule"]["elapsed_weeks"]["delta"]) >= 0
        assert D(delta["internal_delivery_cost"]["delta"]) > 0
        assert D(delta["selling_price"]["delta"]) > 0
        assert delta["effort"]["unit"] == "person_hours"
        assert delta["schedule"]["elapsed_weeks"]["unit"] == "weeks"
        assert delta["schedule"]["end_date"]["unit"] == "calendar_days"
        assert delta["internal_delivery_cost"]["unit"] == delta["selling_price"]["unit"] == "USD"
        scenario = session.get(EngineRun, comparison.scenario_run_id)
        assert scenario.inputs["scenario"]["parameters"] == {"multiplier": "1.1"}
        assert scenario.inputs["packages"] == base.inputs["packages"]
        assert replay_run(session, proposal.id, scenario.id).status == "reproduced"


def test_package_hours_multiplier_scales_only_named_package(db):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal)
    comparison = _create(session, proposal, base, row_id, {
        "kind": "package_hours_multiplier", "package_id": "WP-002", "multiplier": "1.5",
    })
    scenario = session.get(EngineRun, comparison.scenario_run_id)
    before = {entry["package_id"]: entry for entry in base.outputs["packages"]}
    after = {entry["package_id"]: entry for entry in scenario.outputs["packages"]}
    assert D(after["WP-002"]["base_hours"]) == D(before["WP-002"]["base_hours"]) * D("1.5")
    assert after["WP-001"]["base_hours"] == before["WP-001"]["base_hours"]
    assert after["WP-003"]["base_hours"] == before["WP-003"]["base_hours"]
    assert D(_delta(comparison)["effort"]["delta"]) > 0


def test_ai_effect_override_is_materialized_and_reduces_effort(db):  # noqa: F811
    session, proposal = db
    inputs = mixed_input().model_copy(update={"ai": ai_input([application([target("build")])])})
    base, row_id = _base(session, proposal, inputs)
    comparison = _create(session, proposal, base, row_id, {
        "kind": "ai_effect", "assumption_id": "hypothesis.2x", "parameter_type": "throughput_multiplier", "effect": "4",
    })
    scenario = session.get(EngineRun, comparison.scenario_run_id)
    application_output = scenario.inputs["ai"]["applications"][0]
    assert application_output["parameter_type"] == "throughput_multiplier" and application_output["effect"] == "4"
    assert D(_delta(comparison)["effort"]["delta"]) < 0
    assert scenario.outputs["ai"]["use_status"] == "scenario_only"
    assert replay_run(session, proposal.id, scenario.id).status == "reproduced"
    _assert_scenario_trace(session, scenario)


@pytest.mark.parametrize("kind,field,value", [
    ("risk_probability", "probability", "1"),
    ("risk_impact_multiplier", "multiplier", "2"),
])
def test_risk_drivers_change_event_inputs_and_effort(db, kind, field, value):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal, mixed_input().model_copy(update={"risk_model": _risk_with_event()}))
    comparison = _create(session, proposal, base, row_id, {"kind": kind, "risk_id": "RSK-001", field: value})
    scenario = session.get(EngineRun, comparison.scenario_run_id)
    event = scenario.inputs["risk_model"]["events"][0]
    if kind == "risk_probability":
        assert event["probability"] == "1"
    else:
        assert (event["low_hours"], event["mode_hours"], event["high_hours"]) == ("8", "16", "24")
    assert D(_delta(comparison)["effort"]["delta"]) > 0
    assert scenario.outputs["risk"]["use_status"] == "scenario_only"
    assert replay_run(session, proposal.id, scenario.id).status == "reproduced"
    _assert_scenario_trace(session, scenario)


def test_role_availability_extends_schedule_without_changing_effort_or_price(db):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal)
    comparison = _create(session, proposal, base, row_id, {
        "kind": "role_availability", "role": "devops", "hours_per_week": "1",
    })
    scenario = session.get(EngineRun, comparison.scenario_run_id)
    assert scenario.inputs["capacity"]["role_availability"] == {"devops": "1"}
    delta = _delta(comparison)
    assert D(delta["effort"]["delta"]) == 0 and D(delta["selling_price"]["delta"]) == 0
    assert D(delta["schedule"]["elapsed_weeks"]["delta"]) > 0
    assert D(delta["schedule"]["end_date"]["delta"]) > 0
    internal = next(row for row in scenario.outputs["internal"]["rows"] if row["row_id"] == row_id)
    assert internal["role_capacity_short"] == ["devops"]


def test_package_wait_changes_schedule_not_effort_or_price(db):  # noqa: F811
    session, proposal = db
    packages = [sfp_package(), delivery_package(depends_on=["WP-003"]), security_package(depends_on=["R-001"])]
    base, row_id = _base(session, proposal, mixed_input(packages))
    comparison = _create(session, proposal, base, row_id, {"kind": "package_wait_weeks", "package_id": "WP-002", "wait_weeks": "30"})
    scenario = session.get(EngineRun, comparison.scenario_run_id)
    assert scenario.inputs["packages"][1]["wait_weeks"] == "30"
    delta = _delta(comparison)
    assert D(delta["effort"]["delta"]) == 0 and D(delta["selling_price"]["delta"]) == 0
    assert D(delta["schedule"]["elapsed_weeks"]["delta"]) > 0
    assert D(delta["schedule"]["end_date"]["delta"]) > 0


def test_same_p80_quote_percentile_and_not_calculated_cost(db):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal, mixed_input().model_copy(update={"quote_policy": QuotePolicy(percentile=80)}))
    comparison = _create(session, proposal, base, row_id, {"kind": "no_ai"})
    delta = _delta(comparison)
    assert delta["quote_percentile"] == 80
    assert delta["effort"]["status"] == delta["selling_price"]["status"] == "calculated"
    cost = delta["internal_delivery_cost"]
    assert cost["status"] == "not_calculated" and cost["before"] is cost["after"] is cost["delta"] is None
    assert "no labor cost rates" in cost["reason"]


def test_unknown_targets_and_invalid_multipliers_are_refused(db):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal)
    for driver, match in [
        ({"kind": "package_hours_multiplier", "package_id": "WP-999", "multiplier": "2"}, "unknown comparison package"),
        ({"kind": "package_hours_multiplier", "package_id": "WP-001", "multiplier": "2"}, "SFP package hours"),
        ({"kind": "package_wait_weeks", "package_id": "WP-001", "wait_weeks": "2"}, "do not accept"),
        ({"kind": "risk_probability", "risk_id": "RSK-001", "probability": "0.5"}, "require a base run with a risk model"),
        ({"kind": "ai_effect", "assumption_id": "missing", "parameter_type": "throughput_multiplier", "effect": "2"},
         "require a base run with AI"),
        ({"kind": "no_ai"}, "not a capacity row"),
    ]:
        target_row = "missing" if driver == {"kind": "no_ai"} else row_id
        with pytest.raises(ConflictError, match=match):
            _create(session, proposal, base, target_row, driver)
    with pytest.raises(ConflictError, match="greater than zero"):
        _create(session, proposal, base, row_id, {"kind": "pdr_multiplier", "multiplier": "0"})
    with pytest.raises(ValidationError):
        ComparisonInput(base_run_id=base.id, row_id=row_id, driver={"kind": "role_availability", "role": "devops",
                                                                       "hours_per_week": "Infinity"})
    with pytest.raises(ValueError, match="service-stamped"):
        service.create_run(session, proposal.id, mixed_input().model_copy(update={"scenario": {
            "base_run_id": base.id, "comparison_id": uuid4(), "driver": "no_ai", "parameters": {},
        }}))


def test_comparison_model_is_immutable(db):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal)
    comparison = _create(session, proposal, base, row_id, {"kind": "no_ai"})
    comparison.driver_json = "{}"
    session.add(comparison)
    with pytest.raises(ImmutablePayloadError, match="immutable"):
        session.flush()
    session.rollback()


def test_scenario_replay_does_not_read_or_require_the_base_run(db):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal)
    comparison = _create(session, proposal, base, row_id, {"kind": "pdr_multiplier", "multiplier": "1.2"})
    comparison_id, scenario_id = comparison.id, comparison.scenario_run_id
    session.delete(base)
    session.commit()
    assert session.get(EngineRun, scenario_id) is not None
    assert session.get(EstimateComparison, comparison_id) is None
    replayed = replay_run(session, proposal.id, scenario_id)
    assert replayed.status == "reproduced" and replayed.recorded_sha256 == replayed.replayed_sha256



def _without_comparison_id(run):
    outputs = json.loads(run.outputs_json)
    outputs["scenario"]["comparison_id"] = "shared-comparison-id"
    return outputs


def _changed_live_registry(registry):
    constants = dict(registry._constants)
    constants["milestone.cut_hours"] = replace(registry.constant("milestone.cut_hours"), value=D(60))
    return type(registry)(constants)


def _spy_live_catalog_loads(monkeypatch, session, base):
    manifest = json.loads(base.artifacts_json)
    values = [
        (service, "registry", artifacts.registry_from_artifacts(session, manifest)),
        (service, "load_catalog", artifacts.catalog_from_artifacts(session, manifest)),
        ("app.estimation.ai.catalog_loader", "load_ai_catalog", artifacts.ai_from_artifacts(session, manifest)),
        ("app.estimation.risk.catalog_loader", "load_risk_policy", artifacts.risk_from_artifacts(session, manifest)),
        (
            "app.estimation.compute.catalog_loader",
            "load_compute_prices",
            artifacts.compute_prices_from_artifacts(session, manifest),
        ),
    ]
    calls = []
    for owner, name, value in values:
        def load(*args, _name=name, _value=value, **kwargs):
            calls.append(_name)
            return _value

        target = f"{owner}.{name}" if isinstance(owner, str) else owner
        if isinstance(owner, str):
            monkeypatch.setattr(target, load)
        else:
            monkeypatch.setattr(target, name, load)
    for name in ("archive_constants", "archive_catalog"):
        def live_archive(*args, _name=name, **kwargs):
            calls.append(_name)
            raise AssertionError(f"comparison read live {_name}")

        monkeypatch.setattr(artifacts, name, live_archive)
    registry = values[0][2]
    monkeypatch.setattr(service, "registry", lambda: calls.append("registry") or _changed_live_registry(registry))
    return calls


def test_phase3_comparison_uses_only_base_archived_catalog_bytes(db, monkeypatch):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal, mixed_input().model_copy(update={"risk_model": risk_model(100)}))
    driver = {"kind": "pdr_multiplier", "multiplier": "1.2"}
    control = session.get(EngineRun, _create(session, proposal, base, row_id, driver).scenario_run_id)
    calls = _spy_live_catalog_loads(monkeypatch, session, base)

    candidate = session.get(EngineRun, _create(session, proposal, base, row_id, driver).scenario_run_id)
    assert _without_comparison_id(candidate) == _without_comparison_id(control)
    assert candidate.outputs["client"]["milestones"] == control.outputs["client"]["milestones"]
    assert calls == []

    base_manifest = json.loads(base.artifacts_json)
    candidate_manifest = json.loads(candidate.artifacts_json)
    for key in ("files", "method_files", "ai_files", "risk_files", "compute_price_files"):
        assert candidate_manifest[key] == base_manifest[key]
    base_versions = json.loads(base.versions_json)
    candidate_versions = json.loads(candidate.versions_json)
    assert candidate_versions["constants_sha256"] == base_versions["constants_sha256"]
    assert candidate_versions["methods_catalog"] == base_versions["methods_catalog"]
    assert candidate_versions["scenario_engine"] == service.SCENARIO_ENGINE
    assert replay_run(session, proposal.id, candidate.id).status == "reproduced"


def test_phase2_comparison_archives_old_methods_and_only_new_phase3_catalogs(db, monkeypatch):  # noqa: F811
    session, proposal = db
    base, row_id = _base(session, proposal)
    assert "scenario_engine" not in json.loads(base.versions_json)
    driver = {"kind": "pdr_multiplier", "multiplier": "1.2"}
    control = session.get(EngineRun, _create(session, proposal, base, row_id, driver).scenario_run_id)
    control_manifest = json.loads(control.artifacts_json)
    calls = _spy_live_catalog_loads(monkeypatch, session, control)

    candidate = session.get(EngineRun, _create(session, proposal, base, row_id, driver).scenario_run_id)
    assert _without_comparison_id(candidate) == _without_comparison_id(control)
    assert candidate.outputs["client"]["milestones"] == control.outputs["client"]["milestones"]
    assert calls == []

    base_manifest = json.loads(base.artifacts_json)
    candidate_manifest = json.loads(candidate.artifacts_json)
    assert candidate_manifest["files"] == base_manifest["files"]
    assert candidate_manifest["method_files"] == base_manifest["method_files"]
    for key in ("ai_files", "risk_files", "compute_price_files"):
        assert candidate_manifest[key] == control_manifest[key]
    base_versions = json.loads(base.versions_json)
    candidate_versions = json.loads(candidate.versions_json)
    assert candidate_versions["constants_sha256"] == base_versions["constants_sha256"]
    assert candidate_versions["methods_catalog"] == base_versions["methods_catalog"]
    assert candidate_versions["scenario_engine"] == service.SCENARIO_ENGINE
    assert replay_run(session, proposal.id, candidate.id).status == "reproduced"
