"""Create and read immutable sensitivity comparisons without changing the base run or its offer."""

import json
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from sqlmodel import Session, select

from app.estimation.ai.schemas import AiScenarioInput
from app.estimation.canonical import canonical_json, sha256_of
from app.estimation.methods.economics import ECONOMICS_CURRENCY
from app.estimation.methods.plain import Strict
from app.models.engine_run import EngineRun
from app.models.estimate_comparison import EstimateComparison
from app.models.estimation_evidence import EstimateBaseline
from app.services.engine_pricing import ConflictError
from app.services.engine_runs import service
from app.services.engine_runs.schemas import (
    AiEffectDriver,
    ComparisonDriver,
    EngineRunInput,
    NoAiDriver,
    PackageHoursMultiplierDriver,
    PackageWaitWeeksDriver,
    PdrMultiplierDriver,
    RiskImpactMultiplierDriver,
    RiskProbabilityDriver,
    RoleAvailabilityDriver,
    ScenarioInput,
    SfpSizeMultiplierDriver,
)
from app.services.estimation_evidence import artifacts
from app.services.estimation_evidence.audit import record_event
from app.services.estimation_evidence.replay import verify_run


class ComparisonInput(Strict):
    base_run_id: UUID
    row_id: str
    driver: ComparisonDriver


def run_payload_hash(run: EngineRun) -> str:
    return sha256_of({
        "inputs_sha256": run.inputs_sha256,
        "outputs_sha256": run.outputs_sha256,
        "artifacts_sha256": run.artifacts_sha256,
    })


def _base_run(session: Session, proposal_id: UUID, run_id: UUID) -> EngineRun:
    run = service.get_run(session, proposal_id, run_id)
    if run.status != "complete":
        raise ConflictError(f"only a complete run can be compared; this run is {run.status}")
    integrity = verify_run(run)
    if integrity.status != "intact":
        raise ConflictError("the base run must have intact input, output and artifact hashes")
    if run.inputs.get("scenario") is not None:
        raise ConflictError("a comparison scenario run cannot be used as a base run")
    if not run.inputs.get("packages"):
        raise ConflictError("sensitivity comparisons require a work-package base run")
    return run


def _package(inputs: EngineRunInput, package_id: str):
    package = next((item for item in inputs.packages or [] if item.package_id == package_id), None)
    if package is None:
        raise ConflictError(f"unknown comparison package target: {package_id}")
    return package


def _risk_event(inputs: EngineRunInput, risk_id: str):
    if inputs.risk_model is None:
        raise ConflictError("risk comparisons require a base run with a risk model")
    event = next((item for item in inputs.risk_model.events if item.risk_id == risk_id), None)
    if event is None:
        raise ConflictError(f"unknown comparison risk target: {risk_id}")
    return event


def _validate_driver(driver: ComparisonDriver) -> None:
    for field in ("effect", "multiplier", "hours_per_week"):
        value = getattr(driver, field, None)
        if value is not None and value <= 0:
            raise ConflictError(f"comparison {field} must be greater than zero")
    probability = getattr(driver, "probability", None)
    if probability is not None and not Decimal(0) <= probability <= Decimal(1):
        raise ConflictError("comparison probability must be between zero and one")
    wait_weeks = getattr(driver, "wait_weeks", None)
    if wait_weeks is not None and wait_weeks < 0:
        raise ConflictError("comparison wait_weeks must be greater than or equal to zero")


def _materialize(base: EngineRun, data: ComparisonInput, comparison_id: UUID) -> EngineRunInput:
    try:
        inputs = EngineRunInput.model_validate(base.inputs).model_copy(deep=True)
    except ValueError as exc:
        raise ConflictError("the base run's stored inputs no longer validate") from exc
    driver = data.driver
    _validate_driver(driver)
    if isinstance(driver, NoAiDriver):
        inputs.ai = AiScenarioInput()
    elif isinstance(driver, AiEffectDriver):
        if inputs.ai is None:
            raise ConflictError("AI effect comparisons require a base run with AI applications")
        matched = False
        applications = []
        for application in inputs.ai.applications:
            if application.assumption_id == driver.assumption_id:
                matched = True
                application = application.model_copy(update={
                    "parameter_type": driver.parameter_type,
                    "effect": driver.effect,
                })
            applications.append(application)
        if not matched:
            raise ConflictError(f"unknown comparison AI assumption target: {driver.assumption_id}")
        inputs.ai = inputs.ai.model_copy(update={"applications": applications})
    elif isinstance(driver, (SfpSizeMultiplierDriver, PdrMultiplierDriver)):
        if not any(package.method == "sfp_parametric" for package in inputs.packages or []):
            raise ConflictError(f"{driver.kind} requires an SFP package in the base run")
    elif isinstance(driver, PackageHoursMultiplierDriver):
        package = _package(inputs, driver.package_id)
        if package.method == "sfp_parametric":
            raise ConflictError("SFP package hours multipliers are not supported; use scope or PDR multipliers")
    elif isinstance(driver, RiskProbabilityDriver):
        event = _risk_event(inputs, driver.risk_id)
        events = [item.model_copy(update={"probability": driver.probability}) if item.risk_id == event.risk_id else item
                  for item in inputs.risk_model.events]
        inputs.risk_model = inputs.risk_model.model_copy(update={"events": events})
    elif isinstance(driver, RiskImpactMultiplierDriver):
        event = _risk_event(inputs, driver.risk_id)
        events = [item.model_copy(update={
            "low_hours": item.low_hours * driver.multiplier,
            "mode_hours": item.mode_hours * driver.multiplier,
            "high_hours": item.high_hours * driver.multiplier,
        }) if item.risk_id == event.risk_id else item for item in inputs.risk_model.events]
        inputs.risk_model = inputs.risk_model.model_copy(update={"events": events})
    elif isinstance(driver, RoleAvailabilityDriver):
        availability = dict(inputs.capacity.role_availability or {})
        availability[driver.role] = driver.hours_per_week
        inputs.capacity = inputs.capacity.model_copy(update={"role_availability": availability})
    elif isinstance(driver, PackageWaitWeeksDriver):
        package = _package(inputs, driver.package_id)
        if package.method == "sfp_parametric":
            raise ConflictError("SFP packages do not accept external wait weeks")
        packages = [item.model_copy(update={"wait_weeks": driver.wait_weeks})
                    if item.package_id == package.package_id else item for item in inputs.packages or []]
        inputs.packages = packages
    else:
        raise ConflictError("unsupported comparison driver")
    parameters = driver.model_dump(mode="json")
    parameters.pop("kind")
    inputs.scenario = ScenarioInput(
        base_run_id=base.id,
        comparison_id=comparison_id,
        driver=driver.kind,
        parameters=parameters,
        preserve_legacy_ai="scenario_engine" not in json.loads(base.versions_json)
                           and driver.kind not in ("no_ai", "ai_effect"),
    )
    try:
        return EngineRunInput.model_validate(inputs.model_dump(mode="python"))
    except ValueError as exc:
        raise ConflictError(f"the comparison override is invalid: {exc}") from exc


def _row(run: EngineRun, row_id: str) -> dict:
    row = next((item for item in run.outputs.get("client", {}).get("menu", []) if item.get("row_id") == row_id), None)
    if row is None:
        raise ConflictError(f"row {row_id} is not a capacity row of the run")
    return row


def _metric(before: str | None, after: str | None, unit: str, reason: str | None = None) -> dict:
    calculated = before is not None and after is not None
    return {
        "status": "calculated" if calculated else "not_calculated",
        "unit": unit,
        "before": before,
        "after": after,
        "delta": str(Decimal(after) - Decimal(before)) if calculated else None,
        "reason": None if calculated else reason or "a capacity row is not priced",
    }


def _date_metric(before: str | None, after: str | None, reason: str | None = None) -> dict:
    calculated = before is not None and after is not None
    days = (date.fromisoformat(after) - date.fromisoformat(before)).days if calculated else None
    return {
        "status": "calculated" if calculated else "not_calculated",
        "unit": "calendar_days",
        "before": before,
        "after": after,
        "delta": None if days is None else str(days),
        "reason": None if calculated else reason or "a capacity row is not priced",
    }


def _row_value(row: dict, field: str) -> tuple[str | None, str | None]:
    if not row.get("priced"):
        return None, "capacity row is not priced"
    return row.get(field), None


def _economics(run: EngineRun, row_id: str) -> dict:
    return next((item for item in run.outputs.get("internal", {}).get("economics", [])
                 if item.get("row_id") == row_id), {})


def _cost_metric(base: EngineRun, scenario: EngineRun, row_id: str, currency: str) -> dict:
    before_row, after_row = _economics(base, row_id), _economics(scenario, row_id)
    before, after = before_row.get("delivery_cost"), after_row.get("delivery_cost")
    reasons = []
    if before is None:
        reasons.append("base: " + (before_row.get("reason") or "delivery cost is unavailable"))
    if after is None:
        reasons.append("scenario: " + (after_row.get("reason") or "delivery cost is unavailable"))
    return _metric(before, after, currency, "; ".join(reasons) or None)


def _currency(session: Session, base: EngineRun) -> str:
    if base.baseline_id is not None:
        baseline = session.get(EstimateBaseline, base.baseline_id)
        if baseline is not None:
            return baseline.currency
    return ECONOMICS_CURRENCY


def calculate_deltas(session: Session, base: EngineRun, scenario: EngineRun, row_id: str) -> dict:
    before, after = _row(base, row_id), _row(scenario, row_id)
    base_percentile = base.outputs.get("client", {}).get("priced_percentile", 70)
    scenario_percentile = scenario.outputs.get("client", {}).get("priced_percentile", 70)
    if base_percentile != scenario_percentile:
        raise ConflictError("comparison rows must use the same quote percentile")
    effort_before, effort_reason = _row_value(before, "billed_hours")
    effort_after, after_effort_reason = _row_value(after, "billed_hours")
    elapsed_before = before.get("elapsed_weeks", before.get("weeks")) if before.get("priced") else None
    elapsed_after = after.get("elapsed_weeks", after.get("weeks")) if after.get("priced") else None
    price_before, price_reason = _row_value(before, "fee")
    price_after, after_price_reason = _row_value(after, "fee")
    currency = _currency(session, base)
    return {
        "row_id": row_id,
        "quote_percentile": base_percentile,
        "use_status": "scenario_only",
        "effort": _metric(effort_before, effort_after, "person_hours", effort_reason or after_effort_reason),
        "schedule": {
            "elapsed_weeks": _metric(elapsed_before, elapsed_after, "weeks", effort_reason or after_effort_reason),
            "end_date": _date_metric(before.get("end_date") if before.get("priced") else None,
                                     after.get("end_date") if after.get("priced") else None,
                                     effort_reason or after_effort_reason),
        },
        "internal_delivery_cost": _cost_metric(base, scenario, row_id, currency),
        "selling_price": _metric(price_before, price_after, currency, price_reason or after_price_reason),
    }


def _catalog_bundle(session: Session, base: EngineRun) -> dict:
    try:
        versions = json.loads(base.versions_json)
        base_manifest = json.loads(base.artifacts_json)
        if "scenario_engine" in versions:
            phase3_files = {key: base_manifest[key] for key in ("ai_files", "risk_files", "compute_price_files")}
        else:
            phase3_files = artifacts.archive_phase3_catalogs(session)
        manifest = {**base_manifest, **phase3_files}
        return {
            "reg": artifacts.registry_from_artifacts(session, manifest),
            "catalog": artifacts.catalog_from_artifacts(session, manifest),
            "ai_catalog": artifacts.ai_from_artifacts(session, manifest),
            "risk_policy": artifacts.risk_from_artifacts(session, manifest),
            "compute_prices": artifacts.compute_prices_from_artifacts(session, manifest),
            "manifest": manifest,
            "constants_sha256": versions["constants_sha256"],
        }
    except (LookupError, TypeError, ValueError) as exc:
        raise ConflictError(f"the base run's archived catalogs cannot be loaded: {exc}") from exc


def create_comparison(session: Session, proposal_id: UUID, data: ComparisonInput,
                      channel: str = "ui") -> EstimateComparison:
    base = _base_run(session, proposal_id, data.base_run_id)
    _row(base, data.row_id)
    comparison_id = uuid4()
    inputs = _materialize(base, data, comparison_id)
    try:
        scenario = service.create_run(
            session,
            proposal_id,
            inputs,
            created_by=channel,
            allow_scenario=True,
            restamp=False,
            commit=False,
            catalog_bundle=_catalog_bundle(session, base),
        )
        if scenario.status != "complete":
            raise ConflictError(f"the comparison scenario did not complete: {scenario.reason or scenario.status}")
        delta = calculate_deltas(session, base, scenario, data.row_id)
        driver = data.driver.model_dump(mode="json")
        comparison = EstimateComparison(
            id=comparison_id,
            proposal_id=proposal_id,
            base_run_id=base.id,
            scenario_run_id=scenario.id,
            row_id=data.row_id,
            driver_json=canonical_json(driver),
            delta_json=canonical_json(delta),
            driver_sha256=sha256_of(driver),
            delta_sha256=sha256_of(delta),
            base_run_sha256=run_payload_hash(base),
            scenario_run_sha256=run_payload_hash(scenario),
            channel=channel,
        )
        session.add(comparison)
        record_event(session, proposal_id, "comparison", comparison.id, "create", channel, {
            "base_run_id": str(base.id),
            "scenario_run_id": str(scenario.id),
            "row_id": data.row_id,
            "driver": driver,
            "base_run_sha256": comparison.base_run_sha256,
            "scenario_run_sha256": comparison.scenario_run_sha256,
            "driver_sha256": comparison.driver_sha256,
            "delta_sha256": comparison.delta_sha256,
        })
        session.commit()
    except BaseException:
        session.rollback()
        raise
    session.refresh(comparison)
    return comparison


def get_comparison(session: Session, proposal_id: UUID, comparison_id: UUID) -> EstimateComparison:
    comparison = session.get(EstimateComparison, comparison_id)
    if comparison is None or comparison.proposal_id != proposal_id:
        raise LookupError("Estimate comparison not found")
    return comparison


def list_comparisons(session: Session, proposal_id: UUID) -> list[EstimateComparison]:
    return list(session.exec(
        select(EstimateComparison).where(EstimateComparison.proposal_id == proposal_id)
        .order_by(EstimateComparison.created_at, EstimateComparison.id)
    ).all())


def comparison_dict(comparison: EstimateComparison) -> dict:
    return {
        "id": str(comparison.id),
        "proposal_id": str(comparison.proposal_id),
        "base_run_id": str(comparison.base_run_id),
        "scenario_run_id": str(comparison.scenario_run_id),
        "row_id": comparison.row_id,
        "driver": json.loads(comparison.driver_json),
        "delta": json.loads(comparison.delta_json),
        "driver_sha256": comparison.driver_sha256,
        "delta_sha256": comparison.delta_sha256,
        "base_run_sha256": comparison.base_run_sha256,
        "scenario_run_sha256": comparison.scenario_run_sha256,
        "channel": comparison.channel,
        "created_at": comparison.created_at.isoformat(),
    }
