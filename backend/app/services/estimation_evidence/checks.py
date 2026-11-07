"""Independent estimate checks (MET-07): a separately authored package compared with a run's P50, with its
dependence on the primary estimate disclosed, and the owner's reconciliation of a divergence.

A check does not change a run; it is a record beside it. Agreement between runs of the same method is repeatability,
so a check says what it shared with the primary estimate and is called independent only when it shared nothing but
the requirements baseline."""

import json
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import field_validator, model_validator
from sqlmodel import Session, select

from app.estimation.canonical import canonical_json, sha256_of
from app.estimation.methods.calculators import package_estimate
from app.estimation.methods.catalog_loader import MethodCatalog, load_catalog
from app.estimation.methods.packages import WorkPackageInput
from app.estimation.methods.plain import Strict, plain_text
from app.models.engine_run import EngineRun
from app.models.estimate_check import EstimateCheck, EstimateCheckReconciliation
from app.services.engine_pricing import ConflictError
from app.services.engine_runs import service
from app.services.estimation_evidence.artifacts import catalog_from_artifacts
from app.services.estimation_evidence.audit import record_event
from app.services.estimation_evidence.baselines import _atomic

SharedInput = Literal["requirements_baseline", "function_list", "classifications", "primary_estimate", "benchmark"]
Action = Literal["accept_primary", "revise_primary", "accept_check_conditional"]
DIVERGENCE_QUANTUM = Decimal("0.0001")
INDEPENDENT_MAY_SHARE = {"requirements_baseline"}


class CheckInput(Strict):
    method: Literal["bottom_up", "analogy", "expert_judgment"]
    author: str
    authored_independently: bool
    shared_inputs: list[SharedInput] = []
    package: WorkPackageInput

    @field_validator("author")
    @classmethod
    def _author(cls, value: str) -> str:
        return plain_text(value, 120, "author")

    @model_validator(mode="after")
    def _method_matches_package(self):
        if self.package.method != self.method:
            raise ValueError(f"package method {self.package.method} does not match the check method {self.method}")
        return self


def independence(data: CheckInput) -> Literal["independent", "dependent"]:
    """Independent only when authored independently and nothing but the requirements baseline was shared."""
    if data.authored_independently and set(data.shared_inputs) <= INDEPENDENT_MAY_SHARE:
        return "independent"
    return "dependent"


def _catalog(session: Session, run: EngineRun) -> MethodCatalog:
    """The method catalog the run used, or the live one when the run archived none."""
    manifest = json.loads(run.artifacts_json) if run.artifacts_json else {}
    if not manifest.get("method_files"):
        return load_catalog()
    try:
        return catalog_from_artifacts(session, manifest)
    except LookupError as exc:
        raise ConflictError(f"the run's archived method catalog is unavailable: {exc}") from exc


def _primary_p50(run: EngineRun) -> Decimal:
    try:
        value = Decimal(run.outputs["estimate"]["hours"]["P50"])
    except (KeyError, TypeError, ArithmeticError) as exc:
        raise ConflictError("the run has no displayed P50 hours to check against") from exc
    if value <= 0:
        raise ConflictError("the run's P50 hours are not positive; there is nothing to compare a check with")
    return value


def _get_check(session: Session, proposal_id: UUID, check_id: UUID) -> EstimateCheck:
    check = session.get(EstimateCheck, check_id)
    if check is None or check.proposal_id != proposal_id:
        raise LookupError("Check not found")
    return check


def record_check(session: Session, proposal_id: UUID, run_id: UUID, data: CheckInput, channel: str) -> EstimateCheck:
    run = service.get_run(session, proposal_id, run_id)
    if run.status != "complete":
        raise ConflictError(f"only a complete run can be checked; this run is {run.status}")
    primary = _primary_p50(run)
    threshold = Decimal(_catalog(session, run).policy.decisions["check_divergence_threshold"].value)
    total = package_estimate(data.package).base_hours
    divergence = (abs(total - primary) / primary).quantize(DIVERGENCE_QUANTUM)
    payload = canonical_json(data.model_dump(mode="json"))
    check = EstimateCheck(
        proposal_id=proposal_id, run_id=run.id, method=data.method, author=data.author,
        authored_independently=data.authored_independently,
        shared_inputs_json=json.dumps(sorted(set(data.shared_inputs))), independence=independence(data),
        payload_json=payload, payload_sha256=sha256_of(json.loads(payload)), total_hours=str(total),
        primary_p50_hours=str(primary), divergence=str(divergence), threshold=str(threshold),
        status="divergent" if divergence > threshold else "within_threshold", channel=channel)
    with _atomic(session):
        session.add(check)
        record_event(session, proposal_id, "check", check.id, "check_create", channel,
                     {"run_id": str(run.id), "method": check.method, "independence": check.independence,
                      "divergence": check.divergence, "status": check.status})
    session.refresh(check)
    return check


def reconcile_check(session: Session, proposal_id: UUID, check_id: UUID, explanation: str, action: str,
                    channel: str) -> EstimateCheckReconciliation:
    check = _get_check(session, proposal_id, check_id)
    if action not in Action.__args__:
        raise ValueError(f"action must be one of {', '.join(Action.__args__)}")
    text = plain_text(explanation, 1000, "explanation")
    if check.status != "divergent":
        raise ConflictError("only a divergent check needs a reconciliation")
    resolution = EstimateCheckReconciliation(check_id=check.id, explanation=text, action=action, channel=channel)
    with _atomic(session):
        session.add(resolution)
        record_event(session, proposal_id, "check", check.id, "check_reconcile", channel,
                     {"action": action, "reconciliation_id": str(resolution.id)})
    session.refresh(resolution)
    return resolution


def reconciliation_dict(r: EstimateCheckReconciliation) -> dict:
    return {"id": str(r.id), "check_id": str(r.check_id), "explanation": r.explanation, "action": r.action,
            "channel": r.channel, "created_at": r.created_at.isoformat()}


def check_dict(check: EstimateCheck, reconciliations: list[EstimateCheckReconciliation]) -> dict:
    """The check as shown; ``reconciliations`` newest first."""
    state = "within_threshold" if check.status == "within_threshold" else (
        "reconciled" if reconciliations else "divergent_unreconciled")
    shown = [reconciliation_dict(r) for r in reconciliations]
    return {
        "id": str(check.id), "proposal_id": str(check.proposal_id), "run_id": str(check.run_id),
        "method": check.method, "author": check.author, "authored_independently": check.authored_independently,
        "shared_inputs": json.loads(check.shared_inputs_json), "independence": check.independence,
        "package": json.loads(check.payload_json)["package"], "payload_sha256": check.payload_sha256,
        "total_hours": check.total_hours, "primary_p50_hours": check.primary_p50_hours,
        "divergence": check.divergence, "threshold": check.threshold, "status": check.status, "state": state,
        "channel": check.channel, "created_at": check.created_at.isoformat(),
        "reconciliations": shown, "latest_reconciliation": shown[0] if shown else None,
    }


def list_checks(session: Session, proposal_id: UUID, run_id: UUID) -> list[dict]:
    service.get_run(session, proposal_id, run_id)  # 404 for a run of another proposal
    checks = session.exec(select(EstimateCheck).where(EstimateCheck.proposal_id == proposal_id,
                                                      EstimateCheck.run_id == run_id)
                          .order_by(EstimateCheck.created_at.desc(), EstimateCheck.id)).all()
    shown = []
    for check in checks:
        rows = session.exec(select(EstimateCheckReconciliation).where(EstimateCheckReconciliation.check_id == check.id)
                            .order_by(EstimateCheckReconciliation.created_at.desc(),
                                      EstimateCheckReconciliation.id)).all()
        shown.append(check_dict(check, list(rows)))
    return shown
