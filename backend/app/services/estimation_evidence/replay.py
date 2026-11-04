"""Verify and replay stored engine runs from archived artifacts (BOE-04, NFR-02, NFR-03).

Replay never calls create_run or current_commercial: it re-runs the engines over the run's own stamped inputs.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from sqlmodel import Session

from app.estimation.canonical import canonical_json, sha256_of
from app.estimation.registry import registry
from app.models.engine_run import EngineRun
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import EngineRunInput
from app.services.pricing.sliding_rate import load_plan

MAX_DIFFERENCES = 50


@dataclass
class VerifyResult:
    status: Literal["intact", "altered", "legacy_unhashed"]
    mismatches: list[str] = field(default_factory=list)


@dataclass
class ReplayResult:
    status: Literal["reproduced", "differs", "not_replayable"]
    reason: str | None = None
    basis: Literal["archived_artifacts", "legacy_constants_hash_match"] | None = None
    recorded_sha256: str | None = None
    replayed_sha256: str | None = None
    differences: list[str] = field(default_factory=list)


def verify_run(run: EngineRun) -> VerifyResult:
    if run.inputs_sha256 is None or run.outputs_sha256 is None:
        return VerifyResult("legacy_unhashed")
    mismatches = []
    if sha256_of(json.loads(run.inputs_json)) != run.inputs_sha256:
        mismatches.append("inputs")
    if sha256_of(json.loads(run.outputs_json)) != run.outputs_sha256:
        mismatches.append("outputs")
    return VerifyResult("altered" if mismatches else "intact", mismatches)


def _diff(recorded: Any, replayed: Any, path: str, out: list[str]) -> None:
    if len(out) >= MAX_DIFFERENCES:
        return
    if isinstance(recorded, dict) and isinstance(replayed, dict):
        for key in sorted(set(recorded) | set(replayed)):
            _diff(recorded.get(key), replayed.get(key), f"{path}.{key}" if path else str(key), out)
            if len(out) >= MAX_DIFFERENCES:
                return
    elif isinstance(recorded, list) and isinstance(replayed, list):
        for i in range(max(len(recorded), len(replayed))):
            a = recorded[i] if i < len(recorded) else None
            b = replayed[i] if i < len(replayed) else None
            _diff(a, b, f"{path}[{i}]", out)
            if len(out) >= MAX_DIFFERENCES:
                return
    elif canonical_json(recorded) != canonical_json(replayed):
        out.append(path or "$")


def _not_replayable(reason: str) -> ReplayResult:
    return ReplayResult("not_replayable", reason=reason)


def replay_run(session: Session, proposal_id: UUID, run_id: UUID) -> ReplayResult:
    from app.services.engine_runs.service import ENGINE_VERSION, constants_hash, get_run

    run = get_run(session, proposal_id, run_id)
    if verify_run(run).status == "altered":
        return _not_replayable("payload altered")
    versions = json.loads(run.versions_json)
    manifest = json.loads(run.artifacts_json) if run.artifacts_json else {}
    if versions.get("engine") != ENGINE_VERSION:
        commit = manifest.get("git_commit", "unknown")
        return _not_replayable(f"run used engine {versions.get('engine')}, current is {ENGINE_VERSION}; "
                               f"replay with the image built from {commit}")
    if run.schema_version >= 2:
        from app.services.estimation_evidence.artifacts import registry_from_artifacts

        try:
            reg, basis = registry_from_artifacts(session, manifest), "archived_artifacts"
        except (KeyError, TypeError):  # KeyError is a LookupError: catch it first
            return _not_replayable("the run's archived artifact manifest is missing or malformed")
        except LookupError as exc:
            return _not_replayable(str(exc))
    elif versions.get("constants_sha256") == constants_hash():
        reg, basis = registry(), "legacy_constants_hash_match"
    else:
        return _not_replayable("legacy run: constants were not archived and have changed since")
    inputs = EngineRunInput.model_validate_json(run.inputs_json)
    snapshot_text = snapshot_id = None
    # The hashed inputs are authoritative: run.baseline_id is SET NULL when a baseline is deleted.
    if inputs.baseline_id is not None or run.baseline_id is not None:
        from app.services.estimation_evidence.baselines import get_baseline

        if run.baseline_id != inputs.baseline_id:
            return _not_replayable(f"the run's baseline {inputs.baseline_id} is missing")
        try:
            baseline = get_baseline(session, proposal_id, inputs.baseline_id)
        except LookupError:
            return _not_replayable(f"the run's baseline {inputs.baseline_id} is missing")
        snap = (session.get(ProposalDefinitionSnapshot, baseline.definition_snapshot_id)
                if baseline.definition_snapshot_id else None)
        if snap is None:
            return _not_replayable("the baseline's source snapshot is missing")
        snapshot_text, snapshot_id = snap.text, str(snap.id)
    result = run_engines(inputs, reg, load_plan(reg), snapshot=snapshot_text, snapshot_id=snapshot_id)
    recorded = json.loads(run.outputs_json)
    recorded_sha, replayed_sha = sha256_of(recorded), sha256_of(result.outputs)
    if canonical_json(recorded) == canonical_json(result.outputs):
        return ReplayResult("reproduced", basis=basis, recorded_sha256=recorded_sha, replayed_sha256=replayed_sha)
    differences: list[str] = []
    _diff(recorded, json.loads(json.dumps(result.outputs)), "", differences)
    return ReplayResult("differs", basis=basis, recorded_sha256=recorded_sha, replayed_sha256=replayed_sha,
                        differences=differences)
